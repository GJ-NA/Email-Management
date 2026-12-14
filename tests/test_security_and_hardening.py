"""Security hardening regressions: XSS/sandbox, secrets, headers/CORS, SSRF, at-rest crypto, external API, error handlers, Docker & Gunicorn."""

import importlib.util
import ipaddress
import os
import socket
from pathlib import Path
from unittest.mock import patch

import pytest
from werkzeug.exceptions import BadRequest


ROOT_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# XSS sanitization, DOMPurify 3.5.1, iframe sandbox, and escapeJs
# ---------------------------------------------------------------------------

def test_xss_date_sanitization_iframe_sandbox_and_dompurify_351(app_mod):
    cleaned = app_mod.sanitize_mail_date_value('<img src=x onerror=alert(1)>')
    assert '<' not in cleaned and '>' not in cleaned
    assert app_mod.sanitize_mail_date_value('2026-12-05T10:20:30Z').startswith('2026-12-05T')

    web_purify = (ROOT_DIR / 'static' / 'js' / 'vendor' / 'purify.min.js').read_text(encoding='utf-8')
    ext_purify = (ROOT_DIR / 'browser-extension' / 'purify.min.js').read_text(encoding='utf-8')
    assert '3.5.1' in web_purify and '3.5.1' in ext_purify

    emails_js = (ROOT_DIR / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')
    share_js = (ROOT_DIR / 'static' / 'js' / 'email-share.js').read_text(encoding='utf-8')
    sidepanel_js = (ROOT_DIR / 'browser-extension' / 'sidepanel.js').read_text(encoding='utf-8')
    core_js = (ROOT_DIR / 'static' / 'js' / 'index' / '01-core.js').read_text(encoding='utf-8')

    assert '${formatDate(' not in emails_js
    assert '${escapeHtml(formatDate(email.date))}' in emails_js
    assert 'sanitizedBody = email.body' not in emails_js
    assert 'new DOMParser()' not in share_js

    for source in (emails_js, share_js, sidepanel_js):
        assert 'allow-same-origin' not in source
        assert 'allow-scripts' not in source
        assert 'allow-popups allow-popups-to-escape-sandbox' in source
        assert 'no-referrer' in source
        assert 'afterSanitizeAttributes' in source

    assert ".replace(/\"/g, '\\\\u0022')" in core_js
    assert ".replace(/</g, '\\\\u003c')" in core_js

    for html_path in (ROOT_DIR / 'templates' / 'index.html', ROOT_DIR / 'templates' / 'email_share.html'):
        html = html_path.read_text(encoding='utf-8')
        assert 'js/vendor/purify.min.js' in html
        assert 'cdn.jsdelivr.net' not in html and 'unpkg.com' not in html


# ---------------------------------------------------------------------------
# Production secret policy, security headers, CORS allowlist, and SSRF guard
# ---------------------------------------------------------------------------

def test_production_secret_policy_headers_and_cors_allowlist(app_mod, client):
    for weak in ('replace-with-long-random-secret', 'admin123', ''):
        assert app_mod._is_placeholder_secret(weak) is True
    assert app_mod._is_placeholder_secret('a-very-strong-random-secret-value-1234') is False

    with patch.object(app_mod, '_is_test_runtime', return_value=False):
        with patch.dict(os.environ, {'FLASK_ENV': 'production', 'ALLOW_INSECURE_DEFAULTS': ''}):
            assert app_mod._enforce_server_secret_policy() is True
        with patch.dict(os.environ, {'FLASK_ENV': 'production', 'ALLOW_INSECURE_DEFAULTS': 'true'}):
            assert app_mod._enforce_server_secret_policy() is False

    resp = client.get('/login')
    assert resp.headers.get('X-Content-Type-Options') == 'nosniff'
    assert resp.headers.get('X-Frame-Options') == 'DENY'
    assert resp.headers.get('Referrer-Policy') == 'no-referrer'
    assert "default-src 'self'" in resp.headers.get('Content-Security-Policy', '')
    assert 'no-store' in resp.headers.get('Cache-Control', '')

    with patch.dict(os.environ, {'EXTERNAL_API_CORS_ORIGINS': ''}):
        assert client.get('/api/external/accounts', headers={'Origin': 'https://evil.example'}).headers.get('Access-Control-Allow-Origin') is None
    with patch.dict(os.environ, {'EXTERNAL_API_CORS_ORIGINS': 'https://trusted.example'}):
        assert client.get('/api/external/accounts', headers={'Origin': 'https://trusted.example'}).headers.get('Access-Control-Allow-Origin') == 'https://trusted.example'
        assert client.get('/api/external/accounts', headers={'Origin': 'https://evil.example'}).headers.get('Access-Control-Allow-Origin') is None


def test_ssrf_guard_blocks_private_metadata_ipv6_nat64_dns_failure_and_bad_proxies(app_mod, client):
    for bad_host in ('user@evil.com', 'example.com/path', 'bad host', ''):
        with pytest.raises(ValueError):
            app_mod.validate_outbound_host(bad_host)
    for bad_url in ('file:///etc/passwd', 'ftp://example.com/data', 'http://'):
        with pytest.raises(ValueError):
            app_mod.validate_outbound_url(bad_url)

    for ip_str in (
        '127.0.0.1', '10.0.0.1', '192.168.1.1', '169.254.169.254',
        '100.100.100.200', '100.64.0.1', '::ffff:127.0.0.1',
        '::ffff:169.254.169.254', '64:ff9b::169.254.169.254',
    ):
        assert app_mod._is_disallowed_outbound_ip(ipaddress.ip_address(ip_str)) is True

    with patch.dict(os.environ, {'BLOCK_PRIVATE_OUTBOUND_HOSTS': 'false'}):
        assert app_mod.validate_outbound_host('127.0.0.1') == '127.0.0.1'

    with patch.dict(os.environ, {'BLOCK_PRIVATE_OUTBOUND_HOSTS': 'true'}):
        assert app_mod.validate_outbound_url('https://8.8.8.8/api') == 'https://8.8.8.8/api'
        with patch.object(socket, 'getaddrinfo', side_effect=socket.gaierror('DNS error')):
            with pytest.raises(ValueError):
                app_mod.validate_outbound_host('unresolvable.invalid', '测试主机')
        with pytest.raises(ValueError):
            app_mod.validate_proxy_url_outbound('http://127.0.0.1:7890', '主代理')
        bad_grp = client.post('/api/groups', json={'name': 'ssrf-grp', 'proxy_url': 'http://127.0.0.1:7890'})
        assert bad_grp.status_code == 400 and bad_grp.get_json()['success'] is False

    # IMAP message ID validation rejects injection payloads.
    assert app_mod.validate_imap_message_id('12345') == '12345'
    for bad_id in ('', '0', '-5', '1 BODY[TEXT]', '1\r\nLOGOUT', '1:*', 'abc'):
        with pytest.raises(ValueError):
            app_mod.validate_imap_message_id(bad_id)


# ---------------------------------------------------------------------------
# At-rest encryption & External API authorization / scoping
# ---------------------------------------------------------------------------

def test_at_rest_encryption_for_api_key_proxies_cf_password_and_imap_migration(app_mod, client, seed_group, seed_account):
    # API key encrypts on PUT, authorizes via plaintext only, rejects raw ciphertext, fails closed on corrupt ciphertext.
    assert client.put('/api/settings', json={'external_api_key': 'review-api-key-123'}).get_json()['success'] is True
    with app_mod.app.app_context():
        stored = app_mod.get_setting('external_api_key')
        assert stored.startswith('enc:') and 'review-api-key-123' not in stored
        assert app_mod.get_external_api_key() == 'review-api-key-123'

    assert client.get('/api/external/accounts', headers={'X-API-Key': 'review-api-key-123'}).status_code == 200
    assert client.get('/api/external/accounts', headers={'X-API-Key': 'wrong'}).status_code == 401
    assert client.get('/api/external/accounts', headers={'X-API-Key': stored}).status_code == 401

    # Corrupt ciphertext or empty key disables external API (403).
    with app_mod.app.app_context():
        app_mod.set_setting('external_api_key', 'enc:invalid')
        assert app_mod.get_external_api_key() == ''
    assert client.get('/api/external/accounts', headers={'X-API-Key': 'anything'}).status_code == 403

    # Legacy plaintext API key migrates idempotently during init_db.
    with app_mod.app.app_context():
        app_mod.set_setting('external_api_key', 'legacy-review-key')
        app_mod.init_db()
        enc_once = app_mod.get_setting('external_api_key')
        assert enc_once.startswith('enc:') and app_mod.get_external_api_key() == 'legacy-review-key'
        app_mod.init_db()
        assert app_mod.get_setting('external_api_key') == enc_once

    # Group proxy_url & cloudflare_admin_password encrypted at rest.
    gid = seed_group('enc-proxy-grp', proxy_url='http://proxyuser:proxypass@proxy.example.com:8080')
    with app_mod.app.app_context():
        raw_proxy = app_mod.get_db().execute('SELECT proxy_url FROM groups WHERE id = ?', (gid,)).fetchone()['proxy_url']
        assert str(raw_proxy).startswith('enc:') and 'proxypass' not in str(raw_proxy)
        assert app_mod.get_group_by_id(gid)['proxy_url'] == 'http://proxyuser:proxypass@proxy.example.com:8080'

    assert client.put('/api/settings', json={'cloudflare_admin_password': 'cf-secret-pw'}).get_json()['success'] is True
    with app_mod.app.app_context():
        raw_cf = app_mod.get_setting('cloudflare_admin_password')
        assert raw_cf.startswith('enc:') and 'cf-secret-pw' not in raw_cf
        assert app_mod.get_cloudflare_admin_password() == 'cf-secret-pw'

    # Legacy plaintext imap_password gets encrypted by migrate_sensitive_data.
    with app_mod.app.app_context():
        db = app_mod.get_db()
        aid = db.execute(
            "INSERT INTO accounts (email, password, client_id, refresh_token, group_id, account_type, provider, imap_host, imap_port, imap_password) "
            "VALUES ('legacy@163.com', '', '', '', 1, 'imap', '163', 'imap.163.com', 993, 'plain-imap-secret')"
        ).lastrowid
        app_mod.migrate_sensitive_data(db)
        db.commit()
        enc_imap = db.execute('SELECT imap_password FROM accounts WHERE id = ?', (aid,)).fetchone()['imap_password']
        assert enc_imap.startswith('enc:') and app_mod.decrypt_data(enc_imap) == 'plain-imap-secret'


def test_external_api_direct_group_scope_and_sanitized_output(app_mod, client, seed_group, seed_account):
    with app_mod.app.app_context():
        app_mod.set_setting('external_api_key', 'test-external-key-123')
    root_id = seed_group('外部父组')
    child_id = seed_group('外部子组', parent_id=root_id)
    seed_account('ext-root@example.com', group_id=root_id)
    seed_account('ext-child@example.com', group_id=child_id)

    internal = client.get(f'/api/accounts?group_id={root_id}').get_json()
    assert {a['email'] for a in internal['accounts']} == {'ext-root@example.com', 'ext-child@example.com'}

    external = client.get(f'/api/external/accounts?group_id={root_id}', headers={'X-API-Key': 'test-external-key-123'}).get_json()
    assert external['success'] is True and external['total'] == 1
    assert [a['email'] for a in external['accounts']] == ['ext-root@example.com']
    for secret_field in ('password', 'refresh_token', 'imap_password'):
        assert secret_field not in external['accounts'][0]


# ---------------------------------------------------------------------------
# Error handlers, CSRF flag, removed endpoints, Docker & Gunicorn hygiene
# ---------------------------------------------------------------------------

def test_error_handlers_csrf_flag_and_removed_endpoints(app_mod, client):
    app_mod.app.config['TESTING'] = False
    app_mod.app.config['PROPAGATE_EXCEPTIONS'] = False

    assert client.get('/.well-known/appspecific/com.chrome.devtools.json').status_code == 404
    for removed in (
        '/api/skins', '/api/docker-update/status', '/api/version-status',
        '/api/outlook-upload-accounts', '/api/accounts/batch-update-forwarding',
        '/api/settings/test-webdav-backup', '/api/oauth/auth-url',
    ):
        assert client.get(removed).status_code == 404

    with app_mod.app.app_context():
        r500, s500 = app_mod.handle_exception(RuntimeError('boom'))
        assert s500 == 500 and r500.get_json()['success'] is False
        r400, s400 = app_mod.bad_request(BadRequest())
        assert s400 == 400 and r400.get_json()['error'] == '请求格式错误' and 'csrf_error' not in r400.get_json()

    if getattr(app_mod, 'CSRF_AVAILABLE', False):
        app_mod.app.config['WTF_CSRF_ENABLED'] = True
        app_mod.app.config['WTF_CSRF_CHECK_DEFAULT'] = True
        with patch.object(app_mod, 'add_accounts_bulk') as bulk_m:
            csrf_fail = client.post('/api/accounts', json={'account_string': 'a@example.com----p----c----r', 'group_id': 1})
        assert csrf_fail.status_code == 400 and csrf_fail.get_json().get('csrf_error') is True
        bulk_m.assert_not_called()


def test_docker_compose_entrypoint_extension_and_gunicorn_log_redaction():
    dockerfile = (ROOT_DIR / 'Dockerfile').read_text(encoding='utf-8')
    for token in ('gosu', 'appuser', 'docker-entrypoint.sh', 'gunicorn.conf.py'):
        assert token in dockerfile
    assert 'exec gosu appuser "$@"' in (ROOT_DIR / 'docker-entrypoint.sh').read_text(encoding='utf-8')

    compose = (ROOT_DIR / 'docker-compose.yml').read_text(encoding='utf-8')
    assert 'DOCKER_UPDATE_ENABLED=false' in compose
    active_lines = [l.strip() for l in compose.splitlines() if l.strip() and not l.strip().startswith('#')]
    assert not any('/var/run/docker.sock' in l for l in active_lines)

    env_example = (ROOT_DIR / '.env.example').read_text(encoding='utf-8')
    assert 'SESSION_COOKIE_SECURE' in env_example and 'BLOCK_PRIVATE_OUTBOUND_HOSTS' in env_example

    api_client = (ROOT_DIR / 'browser-extension' / 'api-client.js').read_text(encoding='utf-8')
    assert 'chrome.tabs' not in api_client

    spec = importlib.util.spec_from_file_location('gunicorn_conf_mod', ROOT_DIR / 'gunicorn.conf.py')
    gmod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(gmod)
    redacted_share = gmod.redact_access_log_target('GET /share/email/SecretToken123456 HTTP/1.1')
    assert 'SecretToken123456' not in redacted_share and '[REDACTED]' in redacted_share
    redacted_q = gmod.redact_access_log_target('/api/external/emails?api_key=MySecretKey&folder=inbox')
    assert 'MySecretKey' not in redacted_q and 'folder=inbox' in redacted_q
