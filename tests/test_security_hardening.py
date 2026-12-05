import importlib
import os
import socket
import ssl
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask, jsonify, request

from email_management_web import mail_transport


email_management = importlib.import_module('email_management')


class TrustedProxyTests(unittest.TestCase):
    def make_client(self, trusted_proxies=''):
        app = Flask(__name__)

        @app.route('/')
        def identity():
            return jsonify(ip=request.remote_addr, scheme=request.scheme, host=request.host)

        app.wsgi_app = email_management.TrustedProxyFix(app.wsgi_app, trusted_proxies)
        return app.test_client()

    def test_direct_clients_cannot_spoof_forwarded_headers(self):
        client = self.make_client()
        response = client.get('/', headers={
            'X-Forwarded-For': '198.51.100.1',
            'X-Forwarded-Proto': 'https',
            'X-Forwarded-Host': 'attacker.example',
        })
        self.assertEqual(response.get_json(), {
            'ip': '127.0.0.1', 'scheme': 'http', 'host': 'localhost',
        })

    def test_only_the_trusted_immediate_peer_can_forward(self):
        client = self.make_client('127.0.0.1,::1')
        headers = {'X-Forwarded-For': '203.0.113.99, 198.51.100.1'}
        self.assertEqual(client.get('/', headers=headers).get_json()['ip'], '198.51.100.1')
        response = client.get('/', headers=headers, environ_overrides={
            'REMOTE_ADDR': '192.0.2.5',
        })
        self.assertEqual(response.get_json()['ip'], '192.0.2.5')

    def test_invalid_proxy_configuration_fails_closed(self):
        with self.assertRaises(ValueError):
            self.make_client('not-an-ip')

    def test_both_login_routes_ignore_rotating_spoofed_ips(self):
        app = email_management.app
        original = app.wsgi_app
        original_csrf = app.config.get('WTF_CSRF_ENABLED')
        app.config['WTF_CSRF_ENABLED'] = False
        app.wsgi_app = email_management.TrustedProxyFix(app.wsgi_app, '')
        email_management.login_attempts.clear()
        try:
            with patch.object(email_management, 'verify_password', return_value=False), \
                    patch.object(email_management, 'verify_login_password', return_value=False):
                client = app.test_client()
                for index in range(email_management.MAX_LOGIN_ATTEMPTS):
                    response = client.post('/login', json={'password': 'wrong'}, headers={
                        'X-Forwarded-For': f'198.51.100.{index + 1}',
                    })
                    self.assertNotEqual(response.status_code, 429)
                for route in ('/login', '/api/extension/login'):
                    response = client.post(route, json={'password': 'wrong'}, headers={
                        'X-Forwarded-For': '203.0.113.1',
                    })
                    self.assertEqual(response.status_code, 429)
        finally:
            app.wsgi_app = original
            if original_csrf is None:
                app.config.pop('WTF_CSRF_ENABLED', None)
            else:
                app.config['WTF_CSRF_ENABLED'] = original_csrf
            email_management.login_attempts.clear()


class MailTransportSecurityTests(unittest.TestCase):
    def test_default_tls_verifies_hostname_and_certificate(self):
        with patch.dict(os.environ, {'MAIL_TLS_CA_FILE': ''}):
            context = mail_transport.create_mail_ssl_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_private_ca_is_explicitly_passed_to_ssl(self):
        with patch.dict(os.environ, {'MAIL_TLS_CA_FILE': 'private-ca.pem'}), \
                patch.object(mail_transport.ssl, 'create_default_context') as factory:
            mail_transport.create_mail_ssl_context()
        factory.assert_called_once_with(cafile='private-ca.pem')

    def test_invalid_ca_does_not_disable_verification(self):
        with patch.dict(os.environ, {'MAIL_TLS_CA_FILE': 'missing-review-ca.pem'}):
            with self.assertRaises(OSError):
                mail_transport.create_mail_ssl_context()

    def test_proxy_sockets_are_independent_and_do_not_change_global_defaults(self):
        fake_socks = SimpleNamespace(
            SOCKS5=2, SOCKS4=1, HTTP=3, create_connection=Mock(side_effect=lambda *a, **k: object()),
        )
        original_socket = socket.socket
        original_timeout = socket.getdefaulttimeout()
        with patch.object(email_management, 'socks', fake_socks):
            with ThreadPoolExecutor(max_workers=2) as executor:
                connections = list(executor.map(
                    lambda proxy: email_management.create_mail_proxy_socket(
                        'imap.example.com', 993, 45, proxy,
                    ),
                    ['socks5h://user-a:pass-a@127.0.0.1:1080',
                     'socks5://user-b:pass-b@127.0.0.1:1081'],
                ))
        self.assertIsNot(connections[0], connections[1])
        self.assertIs(socket.socket, original_socket)
        self.assertEqual(socket.getdefaulttimeout(), original_timeout)
        calls = {call.kwargs['proxy_username']: call for call in fake_socks.create_connection.call_args_list}
        self.assertEqual(calls['user-a'].kwargs['proxy_password'], 'pass-a')
        self.assertTrue(calls['user-a'].kwargs['proxy_rdns'])
        self.assertEqual(calls['user-b'].kwargs['proxy_port'], 1081)
        self.assertFalse(calls['user-b'].kwargs['proxy_rdns'])

    def test_invalid_proxy_and_missing_dependency_do_not_fall_back_to_direct(self):
        with patch.object(email_management, 'socks', None):
            with self.assertRaises(RuntimeError):
                email_management.create_mail_proxy_socket('mail.example.com', 993, 45, 'socks5://localhost:1080')
        fake_socks = SimpleNamespace(SOCKS5=2, SOCKS4=1, HTTP=3)
        with patch.object(email_management, 'socks', fake_socks):
            with self.assertRaises(ValueError):
                email_management.create_mail_proxy_socket('mail.example.com', 993, 45, 'invalid-proxy')

    def test_tls_failure_closes_the_proxy_socket(self):
        raw_socket = Mock()
        context = Mock()
        context.wrap_socket.side_effect = ssl.SSLCertVerificationError('untrusted certificate')
        with patch.object(email_management, 'create_mail_proxy_socket', return_value=raw_socket):
            with self.assertRaises(ssl.SSLCertVerificationError):
                email_management.wrap_mail_proxy_socket('mail.example.com', 993, 45, 'proxy', context)
        raw_socket.close.assert_called_once()
        context.wrap_socket.assert_called_once_with(raw_socket, server_hostname='mail.example.com')

    def test_both_protocols_wrap_their_own_socket_with_the_target_hostname(self):
        for cls, context_attr in (
            (email_management.ProxyIMAP4SSL, 'ssl_context'),
            (email_management.ProxyPOP3SSL, 'context'),
        ):
            connection = cls.__new__(cls)
            connection.host = 'mail.example.com'
            connection.port = 993
            connection.proxy_url = 'socks5h://localhost:1080'
            context = Mock()
            setattr(connection, context_attr, context)
            with patch.object(email_management, 'wrap_mail_proxy_socket') as wrap:
                self.assertIs(connection._create_socket(45), wrap.return_value)
                wrap.assert_called_once_with(connection.host, 993, 45, connection.proxy_url, context)


class ApiKeyEncryptionTests(unittest.TestCase):
    def setUp(self):
        self.app = email_management.app
        self.context = self.app.app_context()
        self.context.push()
        self.old_key = email_management.get_setting('external_api_key')
        self.old_csrf = self.app.config.get('WTF_CSRF_ENABLED')
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session['logged_in'] = True
            session[email_management.LOGIN_SESSION_EXPIRATION_KEY] = email_management.LOGIN_SESSION_PERMANENT_OPTION
            session['login_session_version'] = email_management.get_login_session_version()

    def tearDown(self):
        email_management.set_setting('external_api_key', self.old_key)
        if self.old_csrf is None:
            self.app.config.pop('WTF_CSRF_ENABLED', None)
        else:
            self.app.config['WTF_CSRF_ENABLED'] = self.old_csrf
        self.context.pop()

    def test_settings_encrypt_key_and_authorization_still_works(self):
        response = self.client.put('/api/settings', json={'external_api_key': 'review-api-key'})
        self.assertTrue(response.get_json()['success'])
        stored = email_management.get_setting('external_api_key')
        self.assertTrue(stored.startswith('enc:'))
        self.assertNotIn('review-api-key', stored)
        self.assertEqual(email_management.get_external_api_key(), 'review-api-key')
        response = self.client.get('/api/settings')
        self.assertEqual(response.get_json()['settings']['external_api_key'], 'review-api-key')
        response = self.client.get('/api/external/accounts', headers={'X-API-Key': 'review-api-key'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get('/api/external/accounts', headers={'X-API-Key': 'wrong'}).status_code, 401)
        self.assertEqual(self.client.get('/api/external/accounts', headers={'X-API-Key': stored}).status_code, 401)

    def test_legacy_key_migration_is_idempotent_and_preserves_value(self):
        email_management.set_setting('external_api_key', 'legacy-review-key')
        self.assertEqual(email_management.get_external_api_key(), 'legacy-review-key')
        email_management.init_db()
        stored = email_management.get_setting('external_api_key')
        self.assertTrue(stored.startswith('enc:'))
        self.assertEqual(email_management.get_external_api_key(), 'legacy-review-key')
        email_management.init_db()
        self.assertEqual(email_management.get_setting('external_api_key'), stored)

    def test_empty_key_remains_disabled(self):
        self.client.put('/api/settings', json={'external_api_key': ''})
        self.assertEqual(email_management.get_external_api_key(), '')
        self.assertEqual(self.client.get('/api/external/accounts', headers={'X-API-Key': 'old'}).status_code, 403)

    def test_corrupt_ciphertext_is_not_accepted_as_an_api_key(self):
        email_management.set_setting('external_api_key', 'enc:invalid')
        self.assertEqual(email_management.get_external_api_key(), '')
        self.assertEqual(
            self.client.get(
                '/api/external/accounts',
                headers={'X-API-Key': 'anything'},
            ).status_code,
            403,
        )


class ComprehensiveSecurityAuditRegressionTests(unittest.TestCase):
    def setUp(self):
        self.app = email_management.app
        self.context = self.app.app_context()
        self.context.push()
        self.old_csrf = self.app.config.get('WTF_CSRF_ENABLED')
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        self._login_session(self.client)
        email_management.login_attempts.clear()
        email_management._sliding_rate_buckets.clear()

    def tearDown(self):
        email_management.login_attempts.clear()
        email_management._sliding_rate_buckets.clear()
        if self.old_csrf is None:
            self.app.config.pop('WTF_CSRF_ENABLED', None)
        else:
            self.app.config['WTF_CSRF_ENABLED'] = self.old_csrf
        self.context.pop()

    def _login_session(self, client):
        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess[email_management.LOGIN_SESSION_EXPIRATION_KEY] = email_management.LOGIN_SESSION_PERMANENT_OPTION
            sess['login_session_version'] = email_management.get_login_session_version()

    def test_h1_date_sanitization_and_frontend_escaping(self):
        cleaned = email_management.sanitize_mail_date_value('<img src=x onerror=alert(1)>')
        self.assertNotIn('<', cleaned)
        self.assertNotIn('>', cleaned)
        normalized = email_management.sanitize_mail_date_value('2026-12-05T10:20:30Z')
        self.assertTrue(normalized.startswith('2026-12-05T'))
        self.assertNotIn('<', normalized)
        from pathlib import Path
        emails_js = (Path(__file__).resolve().parent.parent / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')
        self.assertNotIn('${formatDate(', emails_js)
        self.assertIn('${escapeHtml(formatDate(email.date))}', emails_js)

    def test_h2_h3_m4_iframe_sandbox_dompurify_351_and_no_trust_bypass(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        web_purify = (root / 'static' / 'js' / 'vendor' / 'purify.min.js').read_text(encoding='utf-8')
        ext_purify = (root / 'browser-extension' / 'purify.min.js').read_text(encoding='utf-8')
        self.assertIn('3.5.1', web_purify)
        self.assertIn('3.5.1', ext_purify)

        emails_js = (root / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')
        share_js = (root / 'static' / 'js' / 'email-share.js').read_text(encoding='utf-8')
        sidepanel_js = (root / 'browser-extension' / 'sidepanel.js').read_text(encoding='utf-8')

        for source in (emails_js, share_js, sidepanel_js):
            self.assertNotIn('allow-same-origin', source)
            self.assertNotIn('allow-scripts', source)
            self.assertIn('allow-popups allow-popups-to-escape-sandbox', source)
            self.assertIn('no-referrer', source)
            self.assertIn('afterSanitizeAttributes', source)

        self.assertNotIn('sanitizedBody = email.body', emails_js)
        self.assertNotIn('new DOMParser()', share_js)

    def test_h4_production_secret_policy_rejects_placeholders(self):
        self.assertTrue(email_management._is_placeholder_secret('replace-with-long-random-secret'))
        self.assertTrue(email_management._is_placeholder_secret('admin123'))
        self.assertTrue(email_management._is_placeholder_secret(''))
        self.assertFalse(email_management._is_placeholder_secret('a-very-strong-random-secret-value-1234'))
        with patch.object(email_management, '_is_test_runtime', return_value=False), \
                patch.dict(os.environ, {'FLASK_ENV': 'production', 'ALLOW_INSECURE_DEFAULTS': ''}):
            self.assertTrue(email_management._enforce_server_secret_policy())
        with patch.object(email_management, '_is_test_runtime', return_value=False), \
                patch.dict(os.environ, {'FLASK_ENV': 'production', 'ALLOW_INSECURE_DEFAULTS': 'true'}):
            self.assertFalse(email_management._enforce_server_secret_policy())

    def test_h5_security_headers_and_cors_allowlist(self):
        resp = self.client.get('/login')
        self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(resp.headers.get('X-Frame-Options'), 'DENY')
        self.assertEqual(resp.headers.get('Referrer-Policy'), 'no-referrer')
        self.assertIn("default-src 'self'", resp.headers.get('Content-Security-Policy', ''))
        self.assertIn('no-store', resp.headers.get('Cache-Control', ''))

        with patch.dict(os.environ, {'EXTERNAL_API_CORS_ORIGINS': ''}):
            resp_no_cors = self.client.get('/api/external/accounts', headers={'Origin': 'https://evil.example'})
            self.assertIsNone(resp_no_cors.headers.get('Access-Control-Allow-Origin'))

        with patch.dict(os.environ, {'EXTERNAL_API_CORS_ORIGINS': 'https://trusted.example'}):
            resp_ok_cors = self.client.get('/api/external/accounts', headers={'Origin': 'https://trusted.example'})
            self.assertEqual(resp_ok_cors.headers.get('Access-Control-Allow-Origin'), 'https://trusted.example')
            resp_bad_cors = self.client.get('/api/external/accounts', headers={'Origin': 'https://evil.example'})
            self.assertIsNone(resp_bad_cors.headers.get('Access-Control-Allow-Origin'))

    def test_m1_ssrf_blocks_metadata_ipv6_dns_failure_and_redirects(self):
        import ipaddress as _ipaddress
        for ip_str in (
            '127.0.0.1',
            '169.254.169.254',
            '100.100.100.200',
            '100.64.0.1',
            '::ffff:127.0.0.1',
            '::ffff:169.254.169.254',
            '64:ff9b::169.254.169.254',
        ):
            self.assertTrue(
                email_management._is_disallowed_outbound_ip(_ipaddress.ip_address(ip_str)),
                f'Expected {ip_str} to be blocked',
            )

        with patch.dict(os.environ, {'BLOCK_PRIVATE_OUTBOUND_HOSTS': 'true'}):
            with patch.object(socket, 'getaddrinfo', side_effect=socket.gaierror('DNS error')):
                with self.assertRaises(ValueError):
                    email_management.validate_outbound_host('unresolvable.invalid', '测试主机')
            with self.assertRaises(ValueError):
                email_management.validate_proxy_url_outbound('http://127.0.0.1:7890', '主代理')

            resp = self.client.post('/api/groups', json={
                'name': 'ssrf-proxy-test-grp',
                'proxy_url': 'http://127.0.0.1:7890',
            })
            self.assertEqual(resp.status_code, 400)
            self.assertFalse(resp.get_json()['success'])

    def test_m2_logout_and_sse_refresh_require_post(self):
        self.assertEqual(self.client.get('/logout').status_code, 405)
        self.assertEqual(self.client.get('/api/accounts/refresh-all').status_code, 405)
        self.assertEqual(self.client.get('/api/accounts/refresh-failed-stream').status_code, 405)
        self.assertEqual(self.client.get('/api/accounts/trigger-scheduled-refresh').status_code, 405)

        init_resp = self.client.post('/api/accounts/refresh-all')
        self.assertEqual(init_resp.status_code, 200)
        init_data = init_resp.get_json()
        self.assertTrue(init_data['success'])
        self.assertTrue(init_data['stream_url'].startswith('/api/accounts/refresh-stream/'))

        logout_resp = self.client.post('/logout', headers={'Accept': 'application/json'})
        self.assertEqual(logout_resp.status_code, 200)
        with self.client.session_transaction() as sess:
            self.assertFalse(sess.get('logged_in'))

    def test_m3_imap_id_validation_and_share_folder_isolation(self):
        self.assertEqual(email_management.validate_imap_message_id('12345'), '12345')
        for bad_id in ('', '0', '-5', '1 BODY[TEXT]', '1\r\nLOGOUT', '1:*', 'abc'):
            with self.assertRaises(ValueError):
                email_management.validate_imap_message_id(bad_id)

        email_management.add_account('share-scope-sec@example.com', '', 'cid', 'rt', group_id=1)
        acc = email_management.get_account_by_email('share-scope-sec@example.com')
        try:
            create_resp = self.client.post('/api/email-shares', json={'account_id': acc['id'], 'duration_minutes': 60})
            share = create_resp.get_json()['share']
            token = share['share_url'].rstrip('/').split('/')[-1]

            bad_resp = self.client.get(f'/api/share/email/{token}/email/1%20BODY[TEXT]?folder=inbox&method=imap')
            self.assertEqual(bad_resp.status_code, 400)

            with patch.object(
                email_management,
                'get_email_detail_graph_result',
                return_value={'success': False, 'error': {'code': 'NOT_FOUND', 'message': '未找到邮件', 'details': 'imap_host=secret.internal'}},
            ) as mock_graph:
                detail_resp = self.client.get(f'/api/share/email/{token}/email/valid-msg-id?folder=inbox&method=graph')
                self.assertEqual(detail_resp.status_code, 200)
                body = detail_resp.get_json()
                self.assertFalse(body['success'])
                self.assertNotIn('details', body)
                self.assertNotIn('secret.internal', str(body))
                self.assertEqual(mock_graph.call_args.kwargs.get('folder'), 'inbox')
        finally:
            email_management.delete_account_by_id(acc['id'])

    def test_m5_extension_login_blocks_open_redirect(self):
        for bad_next in ('//evil.com', '/\\evil.com', 'https://evil.com/pwn', '/ok\r\nLocation: //evil.com'):
            self.assertEqual(email_management.normalize_extension_next_path(bad_next), '/')
        self.assertEqual(email_management.normalize_extension_next_path('/#settings'), '/#settings')

        old_pwd = email_management.get_setting('login_password')
        try:
            email_management.set_setting('login_password', email_management.hash_password('ext-secure-pass'))
            anon = self.app.test_client()
            resp = anon.post('/api/extension/login', json={'password': 'ext-secure-pass', 'next': '/#settings'})
            self.assertEqual(resp.status_code, 200)
            launch_url = resp.get_json()['launch_url']
            tampered = f'{launch_url}?next=//evil.com'
            redir = anon.get(tampered, follow_redirects=False)
            self.assertEqual(redir.status_code, 302)
            self.assertEqual(redir.headers.get('Location'), '/#settings')
        finally:
            email_management.set_setting('login_password', old_pwd)

    def test_m6_proxy_and_cloudflare_admin_password_encrypted_at_rest(self):
        db = email_management.get_db()
        gid = email_management.add_group(
            'enc-proxy-sec-grp',
            '',
            '#123456',
            'http://proxyuser:proxypass@proxy.example.com:8080',
        )
        try:
            raw_row = db.execute('SELECT proxy_url FROM groups WHERE id = ?', (gid,)).fetchone()
            self.assertTrue(str(raw_row['proxy_url']).startswith('enc:'))
            self.assertNotIn('proxypass', str(raw_row['proxy_url']))
            loaded = email_management.get_group_by_id(gid)
            self.assertEqual(loaded['proxy_url'], 'http://proxyuser:proxypass@proxy.example.com:8080')
        finally:
            email_management.delete_group_tree(gid)

        old_cf_pw = email_management.get_setting('cloudflare_admin_password')
        try:
            resp = self.client.put('/api/settings', json={'cloudflare_admin_password': 'cf-secret-admin-pw'})
            self.assertTrue(resp.get_json()['success'])
            raw_cf = email_management.get_setting('cloudflare_admin_password')
            self.assertTrue(raw_cf.startswith('enc:'))
            self.assertNotIn('cf-secret-admin-pw', raw_cf)
            self.assertEqual(email_management.get_cloudflare_admin_password(), 'cf-secret-admin-pw')
        finally:
            email_management.set_setting('cloudflare_admin_password', old_cf_pw)

    def test_m7_export_verify_session_binding_and_rate_limit(self):
        old_pwd = email_management.get_setting('login_password')
        try:
            email_management.set_setting('login_password', email_management.hash_password('export-sec-pass'))
            email_management.login_attempts.clear()
            for _ in range(email_management.MAX_LOGIN_ATTEMPTS):
                r = self.client.post('/api/export/verify', json={'password': 'wrong-password'})
                self.assertEqual(r.status_code, 200)
                self.assertFalse(r.get_json()['success'])
            locked = self.client.post('/api/export/verify', json={'password': 'export-sec-pass'})
            self.assertEqual(locked.status_code, 429)

            email_management.login_attempts.clear()
            verify_resp = self.client.post('/api/export/verify', json={'password': 'export-sec-pass'})
            token = verify_resp.get_json()['verify_token']

            other_client = self.app.test_client()
            self._login_session(other_client)
            stolen_resp = other_client.post('/api/accounts/export', json={'verify_token': token})
            self.assertEqual(stolen_resp.status_code, 401)
        finally:
            email_management.set_setting('login_password', old_pwd)

    def test_m8_bcrypt_72_byte_limit_and_api_key_min_length(self):
        too_long = 'A' * 73
        with self.assertRaises(ValueError):
            email_management.hash_password(too_long)

        old_pwd = email_management.get_setting('login_password')
        try:
            email_management.set_setting('login_password', email_management.hash_password('valid-old-pass'))
            resp = self.client.put('/api/settings', json={
                'current_login_password': 'valid-old-pass',
                'login_password': too_long,
            })
            self.assertFalse(resp.get_json()['success'])
            self.assertIn('72', resp.get_json()['error'])
        finally:
            email_management.set_setting('login_password', old_pwd)

        short_key_resp = self.client.put('/api/settings', json={'external_api_key': 'short'})
        self.assertFalse(short_key_resp.get_json()['success'])
        self.assertIn('12', short_key_resp.get_json()['error'])

    def test_deployment_and_gunicorn_log_redaction(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent
        dockerfile = (root / 'Dockerfile').read_text(encoding='utf-8')
        self.assertIn('gosu', dockerfile)
        self.assertIn('appuser', dockerfile)
        self.assertIn('docker-entrypoint.sh', dockerfile)
        self.assertIn('gunicorn.conf.py', dockerfile)

        entrypoint = (root / 'docker-entrypoint.sh').read_text(encoding='utf-8')
        self.assertIn('exec gosu appuser "$@"', entrypoint)

        gunicorn_mod = importlib.import_module('gunicorn_conf_test_probe') if False else None
        spec = importlib.util.spec_from_file_location('gunicorn_conf_mod', root / 'gunicorn.conf.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        redacted_share = mod.redact_access_log_target('GET /share/email/SecretToken123456 HTTP/1.1')
        self.assertNotIn('SecretToken123456', redacted_share)
        self.assertIn('[REDACTED]', redacted_share)
        redacted_q = mod.redact_access_log_target('/api/external/emails?api_key=MySecretKey&folder=inbox')
        self.assertNotIn('MySecretKey', redacted_q)
        self.assertIn('folder=inbox', redacted_q)


if __name__ == '__main__':
    unittest.main()
