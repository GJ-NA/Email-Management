"""Mail transport TLS/proxy isolation, OAuth Graph/IMAP/POP3 protocols, folder resolution, detail fallback, and attachments."""

import inspect
import io
import json
import os
import poplib
import socket
import ssl
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import unquote, urlparse

import pytest
from requests.cookies import extract_cookies_to_jar
from urllib3.response import HTTPResponse

from email_management_web import mail_transport


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeImapMail:
    def __init__(self, selectable=None, list_entries=None):
        self.selectable = set(selectable or [])
        self.list_entries = list_entries or []
        self.logged_out = False
        self.command_events = []

    def login(self, *_args, **_kwargs):
        self.command_events.append('login')
        return 'OK', [b'logged in']

    def xatom(self, *_args, **_kwargs):
        self.command_events.append('xatom')
        return 'OK', [b'ID completed']

    def select(self, name, readonly=True):
        return ('OK', [b'1']) if name in self.selectable else ('NO', [b'folder not found'])

    def list(self):
        return 'OK', self.list_entries

    def uid(self, *_args, **_kwargs):
        return 'OK', [b'']

    def search(self, *_args, **_kwargs):
        return 'OK', [b'']

    def fetch(self, *_args, **_kwargs):
        return 'OK', [b'']

    def logout(self):
        self.logged_out = True
        return 'BYE', [b'logout']


class FakePop3:
    def __init__(self, messages, uidl_lines=None, uidl_supported=True, auth_error=None, quit_error=None):
        self.messages = dict(messages)
        self.uidl_lines = list(uidl_lines or [])
        self.uidl_supported = uidl_supported
        self.auth_error = auth_error
        self.quit_error = quit_error
        self.user_calls, self.password_calls, self.dele_calls = [], [], []
        self.uidl_calls = self.list_calls = self.quit_calls = 0

    def user(self, username):
        self.user_calls.append(username)
        return b'+OK'

    def pass_(self, password):
        self.password_calls.append(password)
        if self.auth_error:
            raise self.auth_error
        return b'+OK'

    def uidl(self):
        self.uidl_calls += 1
        if not self.uidl_supported:
            raise poplib.error_proto('-ERR UIDL unsupported')
        return b'+OK', self.uidl_lines

    def list(self):
        self.list_calls += 1
        return b'+OK', [f'{n} {len(p)}'.encode('ascii') for n, p in sorted(self.messages.items())]

    def retr(self, number):
        return b'+OK', self.messages[int(number)].splitlines()

    def dele(self, number):
        self.dele_calls.append(int(number))
        return b'+OK'

    def rset(self):
        return b'+OK'

    def quit(self):
        self.quit_calls += 1
        if self.quit_error:
            raise self.quit_error
        return b'+OK'


def _build_eml(subject='POP3 subject', body='POP3 body', attachments=()):
    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = 'sender@example.com'
    msg['To'] = 'user@163.com'
    msg['Date'] = 'Sat, 29 Aug 2026 10:00:00 +0800'
    msg.set_content(body)
    for filename, payload in attachments:
        msg.add_attachment(payload, maintype='text', subtype='plain', filename=filename)
    return msg.as_bytes()


# ---------------------------------------------------------------------------
# TLS verification, per-socket proxy isolation, templates, and failover
# ---------------------------------------------------------------------------

def test_mail_tls_verification_and_custom_ca():
    with patch.dict(os.environ, {'MAIL_TLS_CA_FILE': ''}):
        ctx = mail_transport.create_mail_ssl_context()
    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED

    with patch.dict(os.environ, {'MAIL_TLS_CA_FILE': 'private-ca.pem'}), \
            patch.object(mail_transport.ssl, 'create_default_context') as factory:
        mail_transport.create_mail_ssl_context()
    factory.assert_called_once_with(cafile='private-ca.pem')

    with patch.dict(os.environ, {'MAIL_TLS_CA_FILE': 'missing-ca.pem'}):
        with pytest.raises(OSError):
            mail_transport.create_mail_ssl_context()


def test_per_socket_proxy_isolation_tls_wrap_and_protocol_subclasses(app_mod):
    fake_socks = SimpleNamespace(
        SOCKS5=2, SOCKS4=1, HTTP=3, create_connection=Mock(side_effect=lambda *a, **k: object()),
    )
    orig_socket, orig_timeout = socket.socket, socket.getdefaulttimeout()
    with patch.object(app_mod, 'socks', fake_socks):
        with ThreadPoolExecutor(max_workers=2) as pool:
            conns = list(pool.map(
                lambda p: app_mod.create_mail_proxy_socket('imap.example.com', 993, 45, p),
                ['socks5h://user-a:pass-a@127.0.0.1:1080', 'socks5://user-b:pass-b@127.0.0.1:1081'],
            ))
    assert conns[0] is not conns[1]
    assert socket.socket is orig_socket and socket.getdefaulttimeout() == orig_timeout
    calls = {c.kwargs['proxy_username']: c for c in fake_socks.create_connection.call_args_list}
    assert calls['user-a'].kwargs['proxy_rdns'] is True
    assert calls['user-b'].kwargs['proxy_port'] == 1081 and calls['user-b'].kwargs['proxy_rdns'] is False

    # Missing PySocks or malformed proxy never falls back to direct.
    with patch.object(app_mod, 'socks', None):
        with pytest.raises(RuntimeError):
            app_mod.create_mail_proxy_socket('mail.example.com', 993, 45, 'socks5://localhost:1080')
    with patch.object(app_mod, 'socks', fake_socks):
        with pytest.raises(ValueError):
            app_mod.create_mail_proxy_socket('mail.example.com', 993, 45, 'invalid-proxy')

    # TLS error closes raw proxy socket; both IMAP/POP3 subclasses wrap with target host.
    raw_sock, ctx = Mock(), Mock()
    ctx.wrap_socket.side_effect = ssl.SSLCertVerificationError('untrusted')
    with patch.object(app_mod, 'create_mail_proxy_socket', return_value=raw_sock):
        with pytest.raises(ssl.SSLCertVerificationError):
            app_mod.wrap_mail_proxy_socket('mail.example.com', 993, 45, 'proxy', ctx)
    raw_sock.close.assert_called_once()
    ctx.wrap_socket.assert_called_once_with(raw_sock, server_hostname='mail.example.com')

    for cls, attr in ((app_mod.ProxyIMAP4SSL, 'ssl_context'), (app_mod.ProxyPOP3SSL, 'context')):
        conn = cls.__new__(cls)
        conn.host, conn.port, conn.proxy_url = 'mail.example.com', 993, 'socks5h://localhost:1080'
        c = Mock()
        setattr(conn, attr, c)
        with patch.object(app_mod, 'wrap_mail_proxy_socket') as wrap:
            assert conn._create_socket(45) is wrap.return_value
            wrap.assert_called_once_with('mail.example.com', 993, 45, conn.proxy_url, c)


def test_proxy_template_expansion_redaction_socks_placeholder_and_override(app_mod, seed_group, seed_account):
    assert app_mod.format_proxy_for_log('') == '直连(未配置应用代理)'
    assert app_mod.format_proxy_for_log('direct') == 'direct'
    assert app_mod.format_proxy_for_log('socks5h://alice:secret@127.0.0.1:2260') == 'socks5h://alice:***@127.0.0.1:2260'

    # Empty SOCKS password gets placeholder so PySocks performs UserPass auth.
    assert app_mod.resolve_socks_proxy_auth('test.user', '') == ('test.user', app_mod.SOCKS_EMPTY_PASSWORD_PLACEHOLDER)
    prepared = app_mod.prepare_proxy_url_for_transport('socks5h://test.user@10.0.0.1:2260')
    parsed = urlparse(prepared)
    assert unquote(parsed.username) == 'test.user' and unquote(parsed.password)
    assert app_mod.prepare_proxy_url_for_transport('http://test.user@10.0.0.1:2260') == 'http://test.user@10.0.0.1:2260'

    # {mail} placeholder expansion + account override precedence.
    tpl = 'socks5h://outlook.{mail}:tok@127.0.0.1:2260'
    assert app_mod.expand_proxy_url_template(tpl, 'Alice.Bob+tag@outlook.com') == 'socks5h://outlook.alicebobtag:tok@127.0.0.1:2260'
    assert app_mod.expand_proxy_url_template(tpl, '') == tpl

    gid = seed_group(
        'Resin组',
        proxy_url=tpl,
        fallback_proxy_url_1='socks5h://backup.{mail}:tok@127.0.0.1:2260',
        fallback_proxy_url_2='direct',
    )
    acc = seed_account('Alice.Bob@example.com', group_id=gid)
    with app_mod.app.app_context():
        assert app_mod.get_account_proxy_url(acc) == 'socks5h://outlook.alicebob:tok@127.0.0.1:2260'
        assert app_mod.get_account_proxy_failover_urls(acc) == ['socks5h://backup.alicebob:tok@127.0.0.1:2260', 'direct']

    override_acc = seed_account('override@example.com', group_id=gid, proxy_url='socks5h://acct.{mail}:a@127.0.0.1:2260')
    with app_mod.app.app_context():
        assert app_mod.get_account_proxy_url(override_acc) == 'socks5h://acct.override:a@127.0.0.1:2260'


# ---------------------------------------------------------------------------
# OAuth Graph scopes, token cache/singleflight, 401 retry, cookie jar, channels
# ---------------------------------------------------------------------------

def test_oauth_scopes_and_pooled_http_session_cookie_isolation(app_mod):
    assert app_mod.OAUTH_SCOPES == [
        'offline_access',
        'https://graph.microsoft.com/Mail.Read',
        'https://graph.microsoft.com/Mail.ReadWrite',
        'https://graph.microsoft.com/User.Read',
    ]
    assert set(app_mod.OAUTH_SCOPES) - {'offline_access'} == set(app_mod.OAUTH_GRAPH_SCOPES)
    assert app_mod.IMAP_TOKEN_SCOPE == 'https://outlook.office.com/IMAP.AccessAsUser.All offline_access'

    # Pooled HTTP sessions must ignore Set-Cookie to prevent AADSTS50196 request loops.
    app_mod._POOLED_HTTP_SESSIONS.clear()
    for is_direct in (False, True):
        sess = app_mod._get_pooled_http_session(is_direct=is_direct)
        req = app_mod.requests.Request('POST', 'https://login.microsoftonline.com/consumers/oauth2/v2.0/token').prepare()
        raw = HTTPResponse(body=b'{}', headers={'Set-Cookie': 'fpc=poisoned; path=/; secure'}, status=200, preload_content=False)
        extract_cookies_to_jar(sess.cookies, req, raw)
        assert len(sess.cookies) == 0


def test_graph_token_cache_singleflight_401_retry_and_preferred_scope(app_mod):
    calls = 0
    lock = threading.Lock()

    class TokResp:
        def __init__(self, tok, status=200):
            self.status_code = status
            self._tok = tok
            self.text = str(tok)

        def json(self):
            return {'access_token': self._tok, 'expires_in': 3600} if self.status_code == 200 else {'error': 'invalid_scope'}

    def slow_token(*_a, **_kw):
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.03)
        return TokResp('cached-tok-1')

    with patch.object(app_mod, 'request_graph_token_response', side_effect=slow_token):
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(app_mod.get_access_token_graph_result, 'cid-sf', 'rt-sf')
            f2 = pool.submit(app_mod.get_access_token_graph_result, 'cid-sf', 'rt-sf')
            r1, r2 = f1.result(), f2.result()
        r3 = app_mod.get_access_token_graph_result('cid-sf', 'rt-sf')
    assert r1['access_token'] == r2['access_token'] == 'cached-tok-1'
    assert r3.get('cached') is True and calls == 1

    # Stale cached token returning 401 is invalidated and retried automatically.
    app_mod.clear_mail_runtime_caches()
    tokens = iter(['stale-tok', 'fresh-tok'])
    seen_auth = []

    class GraphResp:
        def __init__(self, status, payload):
            self.status_code, self._payload, self.text = status, payload, str(payload)

        def json(self):
            return self._payload

    def fake_get(_url, headers=None, **_kw):
        auth = (headers or {}).get('Authorization', '')
        seen_auth.append(auth)
        return GraphResp(401, {'error': 'InvalidToken'}) if auth == 'Bearer stale-tok' else GraphResp(200, {'value': [{'id': 'm1'}]})

    with patch.object(app_mod, 'request_graph_token_response', side_effect=lambda *_a, **_kw: TokResp(next(tokens))), \
            patch.object(app_mod, 'get_with_proxy_fallback', side_effect=fake_get):
        assert app_mod.get_access_token_graph_result('cid-401', 'rt-401')['access_token'] == 'stale-tok'
        res = app_mod.get_emails_graph('cid-401', 'rt-401')
    assert res['success'] is True and seen_auth == ['Bearer stale-tok', 'Bearer fresh-tok']

    # Preferred scope cache skips previously failing delegated scope on subsequent requests.
    app_mod.clear_mail_runtime_caches()
    posted = []

    def fake_post(_url, data=None, **_kw):
        scope = (data or {}).get('scope', '')
        posted.append(scope)
        return TokResp('', 400) if 'Mail.ReadWrite' in scope else TokResp('scope-ok', 200)

    with patch.object(app_mod, 'post_with_proxy_fallback', side_effect=fake_post):
        assert app_mod.request_graph_token_response('cid-sc', 'rt-sc').status_code == 200
        first_len = len(posted)
        assert first_len >= 2
        assert app_mod.request_graph_token_response('cid-sc', 'rt-sc').status_code == 200
        assert len(posted) == first_len + 1


def test_graph_urls_encode_message_and_attachment_ids(app_mod):
    captured = []

    class Resp:
        status_code = 200
        content = b'raw-eml'
        def json(self):
            return {'id': '1', 'value': [], 'contentBytes': ''}

    def fake_get(url, **_kw):
        captured.append(url)
        return Resp()

    with patch.object(app_mod, 'get_access_token_graph', return_value='tok'), \
            patch.object(app_mod, 'get_access_token_graph_result', return_value={'success': True, 'access_token': 'tok'}), \
            patch.object(app_mod, 'get_with_proxy_fallback', side_effect=fake_get):
        app_mod.get_raw_email_graph('cid', 'rt', 'a/b?c=1')
        app_mod.get_email_detail_graph_result('cid', 'rt', 'a/b?c=1')
        app_mod.get_email_attachments_graph('cid', 'rt', 'a/b?c=1')
        app_mod.download_email_attachment_graph_result('cid', 'rt', 'a/b', 'att/1?x=2')
    assert len(captured) >= 4
    for url in captured:
        assert 'a%2Fb' in url and 'a/b' not in url and 'att/1' not in url


def test_authorization_channel_persistence_across_refresh_list_and_detail(app_mod, seed_account):
    class FakeResp:
        def __init__(self, status, payload):
            self.status_code, self._payload, self.text = status, payload, str(payload)
            self.reason = 'OK' if status == 200 else 'Bad Request'
        def json(self):
            return self._payload

    with patch.object(app_mod, 'request_graph_token_response', return_value=FakeResp(400, {'error_description': 'denied'})), \
            patch.object(app_mod, 'request_imap_token_response', return_value=FakeResp(200, {'refresh_token': 'rot-imap'})):
        assert app_mod.test_refresh_token('cid', 'tok') == (True, None, 'rot-imap')
        assert app_mod.test_refresh_token('cid', 'tok', authorizationtype='graph', return_channel=True) == (True, None, 'rot-imap', 'imap')

    acc = seed_account('channel@example.com', authorizationtype='imap')
    with app_mod.app.app_context():
        # Uses remembered IMAP channel without calling Graph.
        with patch.object(app_mod, 'get_emails_imap_with_server', return_value={'success': True, 'emails': [], 'has_more': False}) as imap_m, \
                patch.object(app_mod, 'get_emails_graph') as graph_m:
            res = app_mod.fetch_account_folder_emails(acc, 'inbox', 0, 20)
        assert res['success'] is True and res['request_method'] == 'imap'
        imap_m.assert_called_once() and graph_m.assert_not_called()

        # Falls back to Graph and updates persisted authorizationtype to graph.
        with patch.object(app_mod, 'get_emails_imap_with_server', return_value={'success': False, 'error': 'imap fail'}), \
                patch.object(app_mod, 'get_emails_graph', return_value={'success': True, 'emails': [], 'has_more': False}):
            res2 = app_mod.fetch_account_folder_emails(acc, 'inbox', 0, 20)
        assert res2['success'] is True and res2['request_method'] == 'graph'
        assert app_mod.get_account_by_id(acc['id'])['authorizationtype'] == 'graph'


# ---------------------------------------------------------------------------
# IMAP folder resolution, batch fetch, connection close, and POP3 support
# ---------------------------------------------------------------------------

def test_imap_id_folder_resolution_batch_fetch_and_connection_lifecycle(app_mod):
    # Contract check on get_emails_imap_with_server signature.
    sig = inspect.signature(app_mod.get_emails_imap_with_server)
    assert list(sig.parameters) == [
        'account', 'client_id', 'refresh_token', 'folder', 'skip', 'top',
        'server', 'proxy_url', 'fallback_proxy_urls',
    ]
    assert sig.parameters['fallback_proxy_urls'].default is None

    # 163 / custom send IMAP ID after login.
    mail = FakeImapMail()
    assert app_mod.login_imap_with_client_identity(mail, 'u@163.com', 'code', provider='163', imap_host='imap.163.com')['status'] == 'OK'
    assert mail.command_events == ['login', 'xatom']

    # Folder resolution for Chinese 126 inbox, Spam alias, and missing folder diagnostics.
    mail_126 = FakeImapMail(selectable={'INBOX.收件箱'}, list_entries=['(\\HasNoChildren) "." "INBOX.收件箱"'.encode('utf-8')])
    selected, _ = app_mod.resolve_imap_folder(mail_126, '126', 'inbox', readonly=True)
    assert selected == 'INBOX.收件箱'

    mail_spam = FakeImapMail(selectable={'INBOX.Spam'}, list_entries=[b'(\\HasNoChildren) "." "INBOX.Spam"'])
    assert app_mod.resolve_imap_folder(mail_spam, 'custom', 'junkemail', readonly=True)[0] == 'INBOX.Spam'

    missing_mail = FakeImapMail(selectable=set(), list_entries=[b'(\\HasNoChildren) "." "INBOX"'])
    with patch.object(app_mod, 'create_imap_connection', return_value=missing_mail):
        nf = app_mod.get_emails_imap_generic('u@example.com', 'pw', 'imap.example.com', folder='deleteditems', provider='custom')
    assert nf['success'] is False and nf['error_code'] == 'IMAP_FOLDER_NOT_FOUND'
    assert json.loads(nf['error']['details'])['available_folders'] == ['INBOX']
    assert missing_mail.logged_out is True

    # Batch IMAP fetch strips <head>/<style> for clean OTP preview.
    html_raw = (
        b'From: ChatGPT <noreply@tm.openai.com>\r\nTo: u@outlook.com\r\n'
        b'Subject: Your verification code\r\nContent-Type: text/html; charset="utf-8"\r\n\r\n'
        b'<html><head><style>.x{display:none}</style></head>'
        b'<body><div>Enter code: <strong>721358</strong></div></body></html>'
    )
    fetch_calls = []

    class BatchImap(FakeImapMail):
        def authenticate(self, *_a, **_kw): return 'OK', [b'']
        def select(self, *_a, **_kw): return 'OK', [b'2']
        def search(self, *_a, **_kw): return 'OK', [b'1 2']
        def fetch(self, msg_set, query):
            fetch_calls.append((msg_set, query))
            return 'OK', [
                (b'1 (INTERNALDATE "24-Nov-2026 13:20:00 +0000" RFC822 {100})', html_raw), b')',
                (b'2 (INTERNALDATE "24-Nov-2026 13:23:00 +0000" RFC822 {100})', html_raw), b')',
            ]

    with patch.object(app_mod, 'get_access_token_imap_result', return_value={'success': True, 'access_token': 'tok'}), \
            patch.object(app_mod, 'create_imap_connection', return_value=BatchImap()):
        res = app_mod.get_emails_imap_with_server('u@outlook.com', 'cid', 'rt', folder='inbox', skip=0, top=20)
    assert res['success'] is True and len(fetch_calls) == 1 and fetch_calls[0][0] == b'2,1'
    assert '721358' in res['emails'][0]['body_preview'] and '<head' not in res['emails'][0]['body_preview'].lower()

    # close_imap_connection skips LOGOUT after errors; timeout scope restores default.
    err_conn, ok_conn = Mock(), Mock()
    app_mod.close_imap_connection(err_conn, had_error=True)
    err_conn.shutdown.assert_called_once()
    err_conn.logout.assert_not_called()
    app_mod.close_imap_connection(ok_conn, had_error=False)
    ok_conn.logout.assert_called_once()

    default_to = app_mod.get_effective_imap_timeout()
    with app_mod.imap_timeout_scope(15.0):
        assert app_mod.get_effective_imap_timeout() == 15.0
    assert app_mod.get_effective_imap_timeout() == default_to


def test_pop3_support_163_fallback_detail_attachment_and_delete(app_mod):
    assert app_mod.get_provider_connection_meta('163', 'u@163.com', 'pop3') == {'host': 'pop.163.com', 'port': 995}

    # 163 IMAP auth failure falls back to POP3 automatically.
    acc = {'email': 'u@163.com', 'password': '', 'account_type': 'imap', 'provider': '163',
           'imap_host': 'imap.163.com', 'imap_port': 993, 'imap_password': 'auth-code'}
    with patch.object(app_mod, 'get_emails_imap_generic', return_value={'success': False, 'error_code': 'IMAP_AUTH_FAILED', 'error': {'code': 'IMAP_AUTH_FAILED', 'message': 'fail'}}), \
            patch.object(app_mod, 'get_emails_pop3', return_value={'success': True, 'emails': [{'id': 'uid-1', 'folder': 'inbox'}], 'method': 'POP3', 'has_more': False}):
        fb = app_mod.fetch_account_folder_emails(acc, 'inbox', 0, 20, '', [])
    assert fb['success'] is True and fb['detected_account_type'] == 'pop3' and fb['detected_imap_port'] == 995

    # UIDL newest-first listing vs message-number fallback.
    raw = _build_eml(subject='With Att', body='hello', attachments=[('note.txt', b'attachment payload')])
    uidl_mail = FakePop3({1: _build_eml('Older'), 2: raw}, uidl_lines=[b'1 uid-old', b'2 uid-new'])
    with patch.object(app_mod, 'create_pop3_connection', return_value=uidl_mail):
        listed = app_mod.get_emails_pop3('u@163.com', 'auth', 'pop.163.com', 995, provider='163', top=20)
    assert [m['id'] for m in listed['emails']] == ['uid-new', 'uid-old'] and uidl_mail.quit_calls == 1

    num_mail = FakePop3({1: _build_eml()}, uidl_supported=False)
    with patch.object(app_mod, 'create_pop3_connection', return_value=num_mail):
        num_res = app_mod.get_emails_pop3('u@163.com', 'auth', 'pop.163.com', 995)
    assert num_res['emails'][0]['id'] == '1' and num_res['emails'][0]['id_mode'] == 'number'

    # Detail + attachment download + delete commit/failure + structured auth/unsupported errors.
    with patch.object(app_mod, 'create_pop3_connection', side_effect=[
        FakePop3({1: raw}, uidl_lines=[b'1 uid-msg']),
        FakePop3({1: raw}, uidl_lines=[b'1 uid-msg']),
    ]):
        det = app_mod.get_email_detail_pop3_result('u@163.com', 'auth', 'pop.163.com', 995, 'uid-msg', provider='163')
        att = app_mod.download_email_attachment_pop3_result('u@163.com', 'auth', 'pop.163.com', 995, 'uid-msg', 'attachment-1', provider='163')
    assert det['success'] is True and det['email']['attachments'][0]['name'] == 'note.txt'
    assert att['success'] is True and att['content'] == b'attachment payload'

    del_ok_mail = FakePop3({1: raw}, uidl_lines=[b'1 uid-del'])
    with patch.object(app_mod, 'create_pop3_connection', return_value=del_ok_mail):
        assert app_mod.delete_emails_pop3_result('u@163.com', 'auth', 'pop.163.com', [{'id': 'uid-del', 'folder': 'inbox'}], 995, '163')['deleted_ids'] == ['uid-del']
    del_err_mail = FakePop3({1: raw}, uidl_lines=[b'1 uid-del'], quit_error=RuntimeError('quit failed'))
    with patch.object(app_mod, 'create_pop3_connection', return_value=del_err_mail):
        assert app_mod.delete_emails_pop3_result('u@163.com', 'auth', 'pop.163.com', [{'id': 'uid-del', 'folder': 'inbox'}], 995, '163')['error']['code'] == 'POP3_DELETE_COMMIT_FAILED'

    auth_mail = FakePop3({1: raw}, auth_error=poplib.error_proto('-ERR auth failed'))
    with patch.object(app_mod, 'create_pop3_connection', return_value=auth_mail):
        assert app_mod.get_emails_pop3('u@163.com', 'bad', 'pop.163.com', 995, provider='163')['error_code'] == 'POP3_AUTH_FAILED'
    assert app_mod.mark_emails_read_pop3_result([{'id': 'uid-1', 'folder': 'inbox'}])['error']['code'] == 'POP3_UNSUPPORTED'


# ---------------------------------------------------------------------------
# Detail fallback, error payload classification, raw .eml, and attachment routes
# ---------------------------------------------------------------------------

def test_detail_fallback_retry_and_mail_fetch_error_classification(app_mod, client, seed_account):
    seed_account('detail@example.com')

    # Graph failure recovers via IMAP detail fallback.
    g_err = app_mod.build_error_payload('EMAIL_DETAIL_FETCH_FAILED', 'Graph denied', 'GraphAPIError', 403, {})
    i_err = app_mod.build_error_payload('EMAIL_DETAIL_FETCH_FAILED', 'IMAP timeout', 'IMAPFetchError', 502, {})
    with patch.object(app_mod, 'get_email_detail_graph_result', return_value={'success': False, 'error': g_err}), \
            patch.object(app_mod, 'get_email_detail_imap_result', return_value={'success': True, 'email': {'id': 'm1', 'subject': 'Recovered', 'body': '<p>ok</p>', 'body_type': 'html', 'attachments': []}}):
        ok = client.get('/api/email/detail@example.com/m1?method=graph&folder=inbox').get_json()
    assert ok['success'] is True and ok['email']['subject'] == 'Recovered'

    # Both fail -> structured details include both protocols.
    with patch.object(app_mod, 'get_email_detail_graph_result', return_value={'success': False, 'error': g_err}), \
            patch.object(app_mod, 'get_email_detail_imap_result', return_value={'success': False, 'error': i_err}):
        both = client.get('/api/email/detail@example.com/m1?method=graph&folder=inbox').get_json()
    assert both['success'] is False and set(both['attempted']) == {'graph', 'imap_new'}

    # IMAP transport error retries once; auth error does not retry.
    t_err = app_mod.build_mail_fetch_error(TimeoutError('timed out'), proxy_url='socks5://127.0.0.1:1080', operation='获取邮件详情')
    with patch.object(app_mod, '_get_email_detail_imap_result_once', side_effect=[{'success': False, 'error': t_err}, {'success': True, 'email': {'id': 'm1'}}]) as once_m, \
            patch.object(app_mod.time, 'sleep'):
        retried = app_mod.get_email_detail_imap_result('detail@example.com', 'cid', 'rt', 'm1')
    assert retried['success'] is True and retried['attempts'] == 2 and once_m.call_count == 2

    auth_err = app_mod.build_error_payload('IMAP_AUTH_FAILED', '认证失败', 'IMAPAuthError', 401, '')
    with patch.object(app_mod, '_get_email_detail_imap_result_once', return_value={'success': False, 'error': auth_err}) as once_m2, \
            patch.object(app_mod.time, 'sleep') as sleep_m:
        no_retry = app_mod.get_email_detail_imap_result('detail@example.com', 'cid', 'rt', 'm1')
    assert no_retry['success'] is False and once_m2.call_count == 1 and sleep_m.call_count == 0

    # MailFetchError classification & credential redaction.
    p_err = app_mod.build_mail_fetch_error(
        app_mod.requests.exceptions.ProxyError('Unable to connect to http://puser:ppass@proxy.example:8080'),
        proxy_url='http://puser:ppass@proxy.example:8080',
    )
    assert p_err['code'] == 'MAIL_PROXY_FAILED' and 'ppass' not in p_err['details'] and '***:***' in p_err['details']
    assert app_mod.build_mail_fetch_error(app_mod.requests.exceptions.ConnectTimeout('t'))['code'] == 'MAIL_NETWORK_TIMEOUT'
    assert app_mod.build_mail_fetch_error(app_mod.requests.exceptions.SSLError('cert'))['code'] == 'MAIL_TLS_FAILED'


def test_raw_email_and_imap_attachment_single_and_zip_download_routes(app_mod, client, seed_account):
    seed_account('raw@example.com')
    with patch.object(app_mod, 'get_raw_email_graph', return_value=b'From: a@b.com\r\nSubject: Raw\r\n\r\nHi'):
        r = client.get('/api/email/raw@example.com/msg-1/raw?method=graph&folder=inbox').get_json()
    assert r['success'] is True and r['filename'] == 'msg-1.eml' and 'Subject: Raw' in r['raw']

    seed_account(
        'att@example.com', account_type='imap', provider='custom',
        imap_host='imap.example.com', imap_port=993, imap_password='secret', client_id='', refresh_token='',
    )
    raw_email = _build_eml('Att Detail', 'body line', attachments=[('report.txt', b'body-1'), ('invoice.txt', b'body-2')])

    class AttImap(FakeImapMail):
        def uid(self, cmd, *_a, **_kw):
            return ('OK', [(b'1 (RFC822 {256}', raw_email)]) if cmd == 'FETCH' else ('OK', [b'1'])

    with patch.object(app_mod, 'create_imap_connection', return_value=AttImap(selectable={'INBOX', '"INBOX"'})):
        det = client.get('/api/email/att@example.com/1001?method=imap&folder=inbox').get_json()
        assert det['success'] is True and det['email']['attachments'][0]['name'] == 'report.txt'

        single = client.get('/api/email/att@example.com/1001/attachments/attachment-1?method=imap&folder=inbox')
        assert single.status_code == 200 and single.data == b'body-1'
        assert "filename*=UTF-8''report.txt" in single.headers.get('Content-Disposition', '')

        z = client.get('/api/email/att@example.com/1001/attachments/download-all?method=imap&folder=inbox')
        assert z.status_code == 200 and z.mimetype == 'application/zip'
        with zipfile.ZipFile(io.BytesIO(z.data)) as arc:
            assert set(arc.namelist()) == {'report.txt', 'invoice.txt'}
            assert arc.read('report.txt') == b'body-1' and arc.read('invoice.txt') == b'body-2'
