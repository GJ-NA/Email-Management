"""Authentication, session lifecycle, rate limiting, extension login, and CLI password reset."""

import importlib.util
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask, jsonify, request


ROOT_DIR = Path(__file__).resolve().parent.parent
_RESET_MOD = None


def _load_reset_mod():
    global _RESET_MOD
    if _RESET_MOD is None:
        spec = importlib.util.spec_from_file_location(
            'reset_login_password',
            ROOT_DIR / 'scripts' / 'reset_login_password.py',
        )
        mod = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(mod)
        _RESET_MOD = mod
    return _RESET_MOD


def _set_login_password(app_mod, plaintext='login-test-password'):
    with app_mod.app.app_context():
        app_mod.set_setting('login_password', app_mod.hash_password(plaintext))
        app_mod.set_setting(
            app_mod.LOGIN_SESSION_VERSION_SETTING_KEY,
            app_mod.DEFAULT_LOGIN_SESSION_VERSION,
        )


def _post_login(app_mod, client, now, password='login-test-password', duration=None):
    payload = {'password': password}
    if duration is not None:
        payload['session_duration_days'] = duration
    with patch.object(app_mod, 'get_login_session_now', return_value=now):
        return client.post('/login', json=payload)


# ---------------------------------------------------------------------------
# TrustedProxyFix & rate limiting
# ---------------------------------------------------------------------------

def _make_proxy_probe_client(app_mod, trusted_proxies=''):
    probe = Flask(__name__)

    @probe.route('/')
    def identity():
        return jsonify(ip=request.remote_addr, scheme=request.scheme, host=request.host)

    probe.wsgi_app = app_mod.TrustedProxyFix(probe.wsgi_app, trusted_proxies)
    return probe.test_client()


def test_trusted_proxy_fix_blocks_spoofing_and_honors_trusted_peer(app_mod):
    direct = _make_proxy_probe_client(app_mod, '')
    resp = direct.get('/', headers={
        'X-Forwarded-For': '198.51.100.1',
        'X-Forwarded-Proto': 'https',
        'X-Forwarded-Host': 'attacker.example',
    })
    assert resp.get_json() == {'ip': '127.0.0.1', 'scheme': 'http', 'host': 'localhost'}

    proxied = _make_proxy_probe_client(app_mod, '127.0.0.1,::1')
    headers = {'X-Forwarded-For': '203.0.113.99, 198.51.100.1'}
    assert proxied.get('/', headers=headers).get_json()['ip'] == '198.51.100.1'
    untrusted_peer = proxied.get('/', headers=headers, environ_overrides={'REMOTE_ADDR': '192.0.2.5'})
    assert untrusted_peer.get_json()['ip'] == '192.0.2.5'

    with pytest.raises(ValueError):
        _make_proxy_probe_client(app_mod, 'not-an-ip')


def test_login_routes_rate_limit_ignoring_spoofed_forwarded_ips(app_mod, anon_client):
    app_mod.app.wsgi_app = app_mod.TrustedProxyFix(app_mod.app.wsgi_app, '')
    with patch.object(app_mod, 'verify_password', return_value=False), \
            patch.object(app_mod, 'verify_login_password', return_value=False):
        for i in range(app_mod.MAX_LOGIN_ATTEMPTS):
            r = anon_client.post('/login', json={'password': 'wrong'}, headers={
                'X-Forwarded-For': f'198.51.100.{i + 1}',
            })
            assert r.status_code != 429
        for route in ('/login', '/api/extension/login'):
            r = anon_client.post(route, json={'password': 'wrong'}, headers={
                'X-Forwarded-For': '203.0.113.1',
            })
            assert r.status_code == 429


def test_rate_limiter_unlocks_cleanly_after_lockout(app_mod):
    ip = '198.51.100.77'
    now = time.time()
    with app_mod.login_attempts_lock:
        app_mod.login_attempts[ip] = {
            'count': app_mod.MAX_LOGIN_ATTEMPTS,
            'last_attempt': now - (app_mod.LOCKOUT_DURATION + 5),
            'locked_until': now - 5,
        }
    allowed, remaining = app_mod.check_rate_limit(ip)
    assert allowed is True
    assert remaining is None
    assert ip not in app_mod.login_attempts


# ---------------------------------------------------------------------------
# Session expiration, password change, logout, and CSRF token endpoint
# ---------------------------------------------------------------------------

def test_login_durations_default_permanent_and_invalid_values(app_mod):
    _set_login_password(app_mod)
    now = 1_700_000_000
    day = 24 * 60 * 60
    assert app_mod.app.config['PERMANENT_SESSION_LIFETIME'] == 180 * day

    for duration in app_mod.LOGIN_SESSION_DURATION_OPTIONS:
        c = app_mod.app.test_client()
        assert _post_login(app_mod, c, now, duration=str(duration)).status_code == 200
        with c.session_transaction() as sess:
            assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == now + duration * day

    default_c = app_mod.app.test_client()
    assert _post_login(app_mod, default_c, now).status_code == 200
    with default_c.session_transaction() as sess:
        assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == now + app_mod.DEFAULT_LOGIN_SESSION_DURATION_DAYS * day

    perm_c = app_mod.app.test_client()
    assert _post_login(app_mod, perm_c, now, duration=app_mod.LOGIN_SESSION_PERMANENT_OPTION).status_code == 200
    with perm_c.session_transaction() as sess:
        assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == app_mod.LOGIN_SESSION_PERMANENT_OPTION
        cookie_exp = app_mod.app.session_interface.get_expiration_time(app_mod.app, sess)
    assert cookie_exp.year == 9999
    with patch.object(app_mod, 'get_login_session_now', return_value=now + 100 * 365 * day):
        assert perm_c.get('/api/settings').status_code == 200
    with app_mod.app.app_context():
        app_mod.rotate_login_session_version()
    assert perm_c.get('/api/settings').status_code == 401

    # Invalid durations must return 400 and keep existing valid session intact.
    c = app_mod.app.test_client()
    assert _post_login(app_mod, c, now, duration=30).status_code == 200
    with c.session_transaction() as sess:
        original_exp = sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY]
    for bad in (60, None, True, 30.0, ''):
        with patch.object(app_mod, 'get_login_session_now', return_value=now):
            r = c.post('/login', json={'password': 'login-test-password', 'session_duration_days': bad})
        assert r.status_code == 400
        assert r.get_json()['error'] == '登录有效期无效'
        with c.session_transaction() as sess:
            assert sess.get('logged_in') is True
            assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == original_exp


def test_session_expiration_is_absolute_across_page_api_and_sse(app_mod):
    _set_login_password(app_mod)
    now = 1_700_000_000
    deadline = now + 7 * 24 * 60 * 60

    c_active = app_mod.app.test_client()
    assert _post_login(app_mod, c_active, now, duration=7).status_code == 200
    with patch.object(app_mod, 'get_login_session_now', return_value=now + 1):
        assert c_active.get('/api/settings').status_code == 200
    with c_active.session_transaction() as sess:
        assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == deadline

    c_page = app_mod.app.test_client()
    assert _post_login(app_mod, c_page, now, duration=7).status_code == 200
    with patch.object(app_mod, 'get_login_session_now', return_value=deadline):
        page_resp = c_page.get('/')
    assert page_resp.status_code == 302
    assert page_resp.headers['Location'].endswith('/login')

    c_api = app_mod.app.test_client()
    assert _post_login(app_mod, c_api, now, duration=7).status_code == 200
    with patch.object(app_mod, 'get_login_session_now', return_value=deadline):
        api_resp = c_api.get('/api/settings')
        sse_init = c_api.post('/api/accounts/refresh-all')
        sse_stream = c_api.get('/api/accounts/refresh-stream/expired-ticket')
    assert api_resp.status_code == 401
    assert api_resp.get_json()['need_login'] is True
    assert sse_init.status_code == 401
    assert sse_stream.status_code == 401
    with c_api.session_transaction() as sess:
        assert not sess.get('logged_in')


def test_password_change_requires_current_rotates_sessions_and_enforces_72_bytes(app_mod):
    _set_login_password(app_mod, 'old-pass-123')
    now = 1_700_000_000
    c1 = app_mod.app.test_client()
    c2 = app_mod.app.test_client()

    # Legacy session (missing explicit expiration) migrates cleanly on first request.
    with c1.session_transaction() as sess:
        sess['logged_in'] = True
        sess['login_session_version'] = app_mod.DEFAULT_LOGIN_SESSION_VERSION
    with patch.object(app_mod, 'get_login_session_now', return_value=now):
        assert c1.get('/api/settings').status_code == 200
    with c1.session_transaction() as sess:
        migrated_exp = sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY]
    assert migrated_exp == now + app_mod.DEFAULT_LOGIN_SESSION_DURATION_DAYS * 24 * 60 * 60

    assert _post_login(app_mod, c2, now, password='old-pass-123').status_code == 200

    # Rejects missing/wrong current password and >72-byte password.
    too_long = 'A' * 73
    with pytest.raises(ValueError):
        app_mod.hash_password(too_long)
    with patch.object(app_mod, 'get_login_session_now', return_value=now):
        bad_cur = c1.put('/api/settings', json={'login_password': 'new-pass-456', 'current_login_password': 'wrong'})
        assert bad_cur.get_json()['success'] is False
        long_resp = c1.put('/api/settings', json={'login_password': too_long, 'current_login_password': 'old-pass-123'})
        assert long_resp.get_json()['success'] is False
        assert '72' in long_resp.get_json()['error']

        # Valid change preserves current client's deadline and invalidates other sessions.
        ok = c1.put('/api/settings', json={'login_password': 'new-pass-456', 'current_login_password': 'old-pass-123'})
        assert ok.status_code == 200 and ok.get_json()['success'] is True
        with c1.session_transaction() as sess:
            assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == migrated_exp
        assert c2.get('/api/settings').status_code == 401


def test_logout_requires_post_and_csrf_token_endpoint_guards(client, anon_client):
    assert anon_client.get('/api/csrf-token').status_code == 401
    csrf_resp = client.get('/api/csrf-token')
    assert csrf_resp.status_code == 200
    assert 'csrf_token' in csrf_resp.get_json()
    assert 'no-store' in csrf_resp.headers.get('Cache-Control', '')
    assert csrf_resp.headers.get('Pragma') == 'no-cache'

    assert client.get('/logout').status_code == 405
    out = client.post('/logout', headers={'Accept': 'application/json'})
    assert out.status_code == 200
    with client.session_transaction() as sess:
        assert not sess.get('logged_in')


def test_extension_login_one_time_ticket_and_open_redirect_protection(app_mod, anon_client):
    _set_login_password(app_mod, 'ext-secure-pass')
    for bad_next in ('//evil.com', '/\\evil.com', 'https://evil.com/pwn', '/ok\r\nLocation: //evil.com'):
        assert app_mod.normalize_extension_next_path(bad_next) == '/'
    assert app_mod.normalize_extension_next_path('/#settings') == '/#settings'

    wrong = anon_client.post('/api/extension/login', json={'password': 'wrong'})
    assert wrong.status_code == 401

    now = 1_700_000_000
    with patch.object(app_mod, 'get_login_session_now', return_value=now):
        resp = anon_client.post('/api/extension/login', json={'password': 'ext-secure-pass', 'next': '/#settings'})
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload['expires_in'] == app_mod.EXTENSION_LOGIN_TOKEN_TTL_SECONDS

    # Tampered query string cannot hijack redirect target.
    with patch.object(app_mod, 'get_login_session_now', return_value=now):
        redir = anon_client.get(f"{payload['launch_url']}?next=//evil.com", follow_redirects=False)
    assert redir.status_code == 302
    assert redir.headers['Location'] == '/#settings'
    with anon_client.session_transaction() as sess:
        assert sess[app_mod.LOGIN_SESSION_EXPIRATION_KEY] == now + app_mod.DEFAULT_LOGIN_SESSION_DURATION_DAYS * 24 * 60 * 60

    # Ticket cannot be reused.
    reuse = anon_client.get(payload['launch_url'], follow_redirects=False)
    assert reuse.status_code == 302
    assert reuse.headers['Location'].endswith('/login')


# ---------------------------------------------------------------------------
# CLI password reset script
# ---------------------------------------------------------------------------

def _create_cli_db(path: Path, password_hash='legacy-old-password', session_version='v0'):
    reset_mod = _load_reset_mod()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute('CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT, updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)')
        conn.execute(
            'CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, '
            'resource_type TEXT NOT NULL, resource_id TEXT, user_ip TEXT, details TEXT, '
            'created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)'
        )
        conn.execute('INSERT INTO settings (key, value) VALUES (?, ?)', (reset_mod.LOGIN_PASSWORD_KEY, password_hash))
        conn.execute('INSERT INTO settings (key, value) VALUES (?, ?)', (reset_mod.LOGIN_SESSION_VERSION_KEY, session_version))
        conn.commit()
    finally:
        conn.close()


def test_cli_reset_password_updates_hash_rotates_session_and_audits(tmp_path):
    reset_mod = _load_reset_mod()
    db_path = tmp_path / 'outlook_accounts.db'
    _create_cli_db(db_path)

    secret = 'super-secret-password-xyz'
    hashed, new_version = reset_mod.reset_login_password(db_path, secret)
    assert hashed.startswith('$2')
    assert new_version != 'v0'
    assert reset_mod.verify_password(secret, hashed) is True
    assert reset_mod.verify_password('legacy-old-password', hashed) is False

    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute('SELECT action, resource_type, resource_id, user_ip, details FROM audit_logs').fetchall()
        assert len(rows) == 1
        assert rows[0][:4] == ('reset_login_password', 'settings', reset_mod.LOGIN_PASSWORD_KEY, 'cli')
        assert secret not in ' '.join(str(p) for p in rows[0])
    finally:
        conn.close()


def test_cli_reset_password_validation_tty_and_main_exit_codes(tmp_path):
    reset_mod = _load_reset_mod()
    db_path = tmp_path / 'outlook_accounts.db'
    _create_cli_db(db_path)

    with pytest.raises(reset_mod.ResetError, match='8'):
        reset_mod.reset_login_password(db_path, 'short')
    assert '不一致' in (reset_mod.validate_new_password('new-password-1', 'new-password-2') or '')
    short_err = reset_mod.validate_new_password('short', 'other') or ''
    assert '8' in short_err and '不一致' not in short_err

    with patch.object(sys.stdin, 'isatty', return_value=False), patch.object(sys.stdout, 'isatty', return_value=True):
        with pytest.raises(reset_mod.ResetError, match='交互'):
            reset_mod.prompt_new_password()

    missing = tmp_path / 'missing.db'
    with patch.dict(os.environ, {'DATABASE_PATH': str(missing)}):
        assert reset_mod.main([]) == 1

    with patch.dict(os.environ, {'DATABASE_PATH': str(db_path)}), \
            patch.object(sys.stdin, 'isatty', return_value=True), \
            patch.object(sys.stdout, 'isatty', return_value=True), \
            patch.object(reset_mod.getpass, 'getpass', side_effect=['integration-pass-1', 'integration-pass-1']):
        assert reset_mod.main([]) == 0
