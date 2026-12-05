import importlib
import io
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


os.environ.setdefault('EMAIL_MANAGEMENT_SKIP_DOTENV', '1')
os.environ.setdefault('SECRET_KEY', 'test-secret-key')
ROOT_DIR = Path(__file__).resolve().parents[1]
if 'DATABASE_PATH' not in os.environ:
    _temp_dir = tempfile.mkdtemp(prefix='Email-Management-audit-fixes-')
    os.environ['DATABASE_PATH'] = os.path.join(_temp_dir, 'test.db')

email_management = importlib.import_module('email_management')


class AuditFixesBackendTests(unittest.TestCase):
    def setUp(self):
        self.app = email_management.app
        self.app.config['TESTING'] = True
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            email_management.init_db()
            session_version = email_management.get_login_session_version()
            db = email_management.get_db()
            for table in (
                'email_share_links',
                'temp_email_tags',
                'temp_email_messages',
                'temp_emails',
                'outlook_upload_accounts',
                'account_tags',
                'account_aliases',
                'accounts',
                'tags',
            ):
                db.execute(f'DELETE FROM {table}')
            db.execute("DELETE FROM groups WHERE id != 1 AND name != '临时邮箱'")
            db.commit()

        with self.client.session_transaction() as sess:
            sess['logged_in'] = True
            sess[email_management.LOGIN_SESSION_EXPIRATION_KEY] = (
                email_management.LOGIN_SESSION_PERMANENT_OPTION
            )
            sess['login_session_version'] = session_version

    def tearDown(self):
        email_management.login_attempts.clear()

    def test_rate_limiter_unlocks_cleanly_without_double_lockout(self):
        ip = '198.51.100.77'
        now = time.time()
        with email_management.login_attempts_lock:
            email_management.login_attempts[ip] = {
                'count': email_management.MAX_LOGIN_ATTEMPTS,
                'last_attempt': now - (email_management.LOCKOUT_DURATION + 5),
                'locked_until': now - 5,
            }

        allowed, remaining = email_management.check_rate_limit(ip)
        self.assertTrue(allowed)
        self.assertIsNone(remaining)
        self.assertNotIn(ip, email_management.login_attempts)

    def test_migrate_sensitive_data_encrypts_plaintext_imap_password(self):
        with self.app.app_context():
            db = email_management.get_db()
            cursor = db.execute(
                '''
                INSERT INTO accounts (
                    email, password, client_id, refresh_token, group_id,
                    account_type, provider, imap_host, imap_port, imap_password
                )
                VALUES (?, '', '', '', 1, 'imap', '163', 'imap.163.com', 993, ?)
                ''',
                ('legacy-imap@163.com', 'plain-imap-secret'),
            )
            account_id = cursor.lastrowid
            db.commit()

            email_management.migrate_sensitive_data(db)
            db.commit()
            row = db.execute(
                'SELECT imap_password FROM accounts WHERE id = ?',
                (account_id,),
            ).fetchone()

        self.assertTrue(row['imap_password'].startswith('enc:'))
        self.assertEqual(email_management.decrypt_data(row['imap_password']), 'plain-imap-secret')

    def test_pop3_verify_statuses_included_in_filter_clauses(self):
        ok_clause, ok_params = email_management.build_account_verify_status_filter_clause('email_ok')
        self.assertIn('pop3_password_ok', ok_clause)
        self.assertEqual(ok_params, [])

        invalid_clause, invalid_params = email_management.build_account_verify_status_filter_clause('invalid')
        self.assertIn('pop3_password_failed', invalid_params)
        self.assertIn('verify_status', invalid_clause)

    def test_pop3_accounts_are_skipped_by_single_and_selected_refresh(self):
        with self.app.app_context():
            db = email_management.get_db()
            cursor = db.execute(
                '''
                INSERT INTO accounts (
                    email, password, client_id, refresh_token, group_id,
                    account_type, provider, imap_host, imap_port, imap_password
                )
                VALUES (?, '', '', '', 1, 'pop3', '163', 'pop.163.com', 995, ?)
                ''',
                ('pop-refresh@163.com', email_management.encrypt_data('auth-code')),
            )
            account_id = int(cursor.lastrowid)
            db.commit()

        single_resp = self.client.post(f'/api/accounts/{account_id}/refresh')
        single_payload = single_resp.get_json()
        self.assertFalse(single_payload['success'])
        self.assertIn('POP3', single_payload['error'])

        selected_resp = self.client.post(
            '/api/accounts/refresh-selected',
            json={'account_ids': [account_id]},
        )
        selected_payload = selected_resp.get_json()
        self.assertTrue(selected_payload['success'])
        self.assertEqual(selected_payload['skipped_count'], 1)
        self.assertEqual(selected_payload['failed_count'], 0)

    def test_settings_endpoint_does_not_expose_raw_login_password_hash(self):
        response = self.client.get('/api/settings')
        self.assertEqual(response.status_code, 200)
        settings = response.get_json()['settings']
        self.assertNotIn('login_password', settings)
        self.assertIn('login_password_masked', settings)

    def test_cloudflare_ai_test_does_not_send_saved_key_to_different_url(self):
        with self.app.app_context():
            email_management.set_setting('cloudflare_ai_username_api_url', 'https://saved.example/v1/chat/completions')
            email_management.set_setting_encrypted('cloudflare_ai_username_api_key', 'super-secret-ai-key')

        captured = {}

        def fake_request(config, count):
            captured['config'] = dict(config)
            return {'success': False, 'error': 'missing key'}

        with patch.object(email_management, 'request_cloudflare_ai_usernames', side_effect=fake_request):
            self.client.post(
                '/api/cloudflare/ai-usernames/test',
                json={'api_url': 'https://attacker.example/steal', 'model': 'gpt-4o-mini'},
            )
        self.assertEqual(captured['config'].get('api_key', ''), '')

        with patch.object(email_management, 'request_cloudflare_ai_usernames', side_effect=fake_request):
            self.client.post(
                '/api/cloudflare/ai-usernames/test',
                json={'api_url': 'https://saved.example/v1/chat/completions', 'model': 'gpt-4o-mini'},
            )
        self.assertEqual(captured['config'].get('api_key', ''), 'super-secret-ai-key')

    def test_gptmail_and_duckmail_removed_returns_400_and_404(self):
        domains_resp = self.client.get('/api/duckmail/domains')
        self.assertEqual(domains_resp.status_code, 404)

        for provider in ('gptmail', 'duckmail'):
            gen_resp = self.client.post('/api/temp-emails/generate', json={'provider': provider})
            self.assertEqual(gen_resp.status_code, 400)
            self.assertFalse(gen_resp.get_json()['success'])

            imp_resp = self.client.post(
                '/api/temp-emails/import',
                json={'provider': provider, 'account_string': f'test-{provider}@example.com'},
            )
            self.assertEqual(imp_resp.status_code, 400)
            self.assertFalse(imp_resp.get_json()['success'])

        settings_resp = self.client.get('/api/settings')
        self.assertEqual(settings_resp.status_code, 200)
        settings = settings_resp.get_json()['settings']
        self.assertNotIn('gptmail_api_key', settings)
        self.assertNotIn('duckmail_base_url', settings)
        self.assertNotIn('duckmail_api_key', settings)

    def test_temp_email_import_applies_tags_for_cloudflare(self):
        with self.app.app_context():
            tag_id = email_management.add_tag('temp-tag', '#2563eb')
            channel_id, error = email_management.create_cloudflare_channel(
                name='cf-tag-test',
                worker_domain='worker.example.workers.dev',
                email_domains='example.com',
                admin_password='secret',
                enabled=True,
                is_default=True,
            )
            self.assertIsNone(error)

        cf_resp = self.client.post(
            '/api/temp-emails/import',
            json={
                'provider': 'cloudflare',
                'cloudflare_channel_id': channel_id,
                'account_string': 'cf-tagged@example.com',
                'tag_ids': [tag_id],
            },
        )
        self.assertEqual(cf_resp.status_code, 200)
        self.assertTrue(cf_resp.get_json()['success'])

        with self.app.app_context():
            db = email_management.get_db()
            rows = db.execute(
                '''
                SELECT te.email, tet.tag_id
                FROM temp_emails te
                JOIN temp_email_tags tet ON tet.temp_email_id = te.id
                '''
            ).fetchall()
        tagged = {(row['email'], row['tag_id']) for row in rows}
        self.assertIn(('cf-tagged@example.com', tag_id), tagged)

    def test_graph_urls_encode_message_and_attachment_ids(self):
        captured_urls = []

        class FakeResp:
            status_code = 200
            content = b'raw-eml'
            def json(self):
                return {'id': '1', 'value': [], 'contentBytes': ''}

        def fake_get(url, **kwargs):
            captured_urls.append(url)
            return FakeResp()

        with patch.object(email_management, 'get_access_token_graph', return_value='tok'), \
             patch.object(email_management, 'get_access_token_graph_result', return_value={'success': True, 'access_token': 'tok'}), \
             patch.object(email_management, 'get_with_proxy_fallback', side_effect=fake_get):
            email_management.get_raw_email_graph('cid', 'rt', 'a/b?c=1')
            email_management.get_email_detail_graph_result('cid', 'rt', 'a/b?c=1')
            email_management.get_email_attachments_graph('cid', 'rt', 'a/b?c=1')
            email_management.download_email_attachment_graph_result('cid', 'rt', 'a/b', 'att/1?x=2')

        for url in captured_urls:
            self.assertNotIn('a/b', url)
            self.assertNotIn('att/1', url)
            self.assertIn('a%2Fb', url)

    def test_revoked_share_page_hides_account_email(self):
        with self.app.app_context():
            email_management.add_account('secret-shared@example.com', '', 'cid', 'rt', group_id=1)
            acc = email_management.get_account_by_email('secret-shared@example.com')

        create_resp = self.client.post('/api/email-shares', json={'account_id': acc['id'], 'duration_minutes': 60})
        share = create_resp.get_json()['share']
        token = share['share_url'].rstrip('/').split('/')[-1]
        self.client.post(f"/api/email-shares/{share['id']}/cancel")

        page_resp = self.client.get(f'/share/email/{token}')
        self.assertEqual(page_resp.status_code, 200)
        self.assertNotIn('secret-shared@example.com', page_resp.get_data(as_text=True))

    def test_load_verify_accounts_resolves_group_proxy_and_mail_placeholder(self):
        with self.app.app_context():
            db = email_management.get_db()
            cursor = db.execute(
                "INSERT INTO groups (name, description, color, proxy_url) VALUES (?, '', '#1a1a1a', ?)",
                ('代理分组', 'socks5h://pool.{mail}:pass@127.0.0.1:1080'),
            )
            group_id = int(cursor.lastrowid)
            db.commit()
            email_management.add_account('Alice.Smith@outlook.com', '', 'cid', 'rt', group_id=group_id)
            acc = email_management.get_account_by_email('Alice.Smith@outlook.com')

        loaded = email_management.load_verify_accounts([acc['id']])
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]['proxy_url'], 'socks5h://pool.alicesmith:pass@127.0.0.1:1080')
        self.assertTrue(loaded[0]['_proxy_resolved'])

    def test_validate_outbound_host_and_url_ssrf_guard(self):
        # Always reject malformed hosts and non-http(s) schemes regardless of env flag
        for bad_host in ('user@evil.com', 'example.com/path', 'bad host', ''):
            with self.assertRaises(ValueError):
                email_management.validate_outbound_host(bad_host)

        for bad_url in ('file:///etc/passwd', 'ftp://example.com/data', 'http://'):
            with self.assertRaises(ValueError):
                email_management.validate_outbound_url(bad_url)

        # Default (BLOCK_PRIVATE_OUTBOUND_HOSTS unset/false): private/loopback targets remain allowed for LAN self-hosting
        with patch.dict(os.environ, {'BLOCK_PRIVATE_OUTBOUND_HOSTS': 'false'}, clear=False):
            self.assertEqual(email_management.validate_outbound_host('127.0.0.1'), '127.0.0.1')
            self.assertEqual(
                email_management.validate_outbound_url('http://192.168.1.10:8080/dav'),
                'http://192.168.1.10:8080/dav',
            )

        # Strict mode (BLOCK_PRIVATE_OUTBOUND_HOSTS=true): blocks loopback, RFC1918, and link-local/metadata
        with patch.dict(os.environ, {'BLOCK_PRIVATE_OUTBOUND_HOSTS': 'true'}, clear=False):
            for blocked_host in ('localhost', '127.0.0.1', '10.0.0.1', '192.168.1.1', '169.254.169.254'):
                with self.assertRaises(ValueError):
                    email_management.validate_outbound_host(blocked_host)
            for blocked_url in (
                'http://127.0.0.1:8080/api',
                'http://169.254.169.254/latest/meta-data/',
                'https://localhost/webhook',
            ):
                with self.assertRaises(ValueError):
                    email_management.validate_outbound_url(blocked_url)
            self.assertEqual(
                email_management.validate_outbound_url('https://8.8.8.8/api'),
                'https://8.8.8.8/api',
            )

    def test_sync_account_sort_order_preserves_manual_sort_order_gte_2(self):
        with self.app.app_context():
            email_management.add_account('auto-sort@example.com', '', 'cid', 'rt', group_id=1)
            email_management.add_account('manual-sort@example.com', '', 'cid', 'rt', group_id=1)
            auto_acc = email_management.get_account_by_email('auto-sort@example.com')
            manual_acc = email_management.get_account_by_email('manual-sort@example.com')
            db = email_management.get_db()
            db.execute('UPDATE accounts SET sort_order = 5 WHERE id = ?', (manual_acc['id'],))
            tag_id = int(db.execute("INSERT INTO tags (name, color) VALUES ('重要', '#0078d4')").lastrowid)
            db.commit()

        add_resp = self.client.post('/api/accounts/tags', json={
            'account_ids': [auto_acc['id'], manual_acc['id']],
            'tag_id': tag_id,
            'action': 'add',
        })
        self.assertTrue(add_resp.get_json()['success'])

        with self.app.app_context():
            db = email_management.get_db()
            self.assertEqual(db.execute('SELECT sort_order FROM accounts WHERE id = ?', (auto_acc['id'],)).fetchone()['sort_order'], 1)
            self.assertEqual(db.execute('SELECT sort_order FROM accounts WHERE id = ?', (manual_acc['id'],)).fetchone()['sort_order'], 5)

        rm_resp = self.client.post('/api/accounts/tags', json={
            'account_ids': [auto_acc['id'], manual_acc['id']],
            'tag_id': tag_id,
            'action': 'remove',
        })
        self.assertTrue(rm_resp.get_json()['success'])

        with self.app.app_context():
            db = email_management.get_db()
            self.assertEqual(db.execute('SELECT sort_order FROM accounts WHERE id = ?', (auto_acc['id'],)).fetchone()['sort_order'], 0)
            self.assertEqual(db.execute('SELECT sort_order FROM accounts WHERE id = ?', (manual_acc['id'],)).fetchone()['sort_order'], 5)


class AuditFixesFrontendContractsTests(unittest.TestCase):
    def test_fullscreen_iframe_is_sandboxed_and_dompurify_is_guarded(self):
        emails_js = (ROOT_DIR / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')
        self.assertIn("newIframe.setAttribute('sandbox', 'allow-popups allow-popups-to-escape-sandbox')", emails_js)
        self.assertNotIn('allow-same-origin', emails_js)
        self.assertNotIn('allow-scripts', emails_js)
        self.assertIn("window.DOMPurify && typeof window.DOMPurify.sanitize === 'function'", emails_js)

    def test_escape_js_blocks_html_attribute_breakout(self):
        core_js = (ROOT_DIR / 'static' / 'js' / 'index' / '01-core.js').read_text(encoding='utf-8')
        self.assertIn(".replace(/\"/g, '\\\\u0022')", core_js)
        self.assertIn(".replace(/</g, '\\\\u003c')", core_js)
        self.assertIn(".replace(/&/g, '\\\\u0026')", core_js)

    def test_verify_js_counts_pop3_password_ok_as_success(self):
        verify_js = (ROOT_DIR / 'static' / 'js' / 'index' / '13-verify.js').read_text(encoding='utf-8')
        self.assertIn("'pop3_password_ok'", verify_js)

    def test_export_group_clears_stale_upload_account_ids(self):
        accounts_js = (ROOT_DIR / 'static' / 'js' / 'index' / '04-accounts.js').read_text(encoding='utf-8')
        start = accounts_js.index('async function exportSelectedGroups()')
        end = accounts_js.index('function startSelectedAccountExport', start)
        self.assertIn('pendingExportUploadAccountIds = [];', accounts_js[start:end])

    def test_local_dompurify_and_share_page_integrity(self):
        web_purify = ROOT_DIR / 'static' / 'js' / 'vendor' / 'purify.min.js'
        ext_purify = ROOT_DIR / 'browser-extension' / 'purify.min.js'
        self.assertTrue(web_purify.is_file() and web_purify.stat().st_size > 10000)
        self.assertTrue(ext_purify.is_file() and ext_purify.stat().st_size > 10000)

        index_html = (ROOT_DIR / 'templates' / 'index.html').read_text(encoding='utf-8')
        self.assertIn("js/vendor/purify.min.js", index_html)
        self.assertNotIn('cdn.jsdelivr.net', index_html)
        self.assertNotIn('unpkg.com', index_html)

        share_html = (ROOT_DIR / 'templates' / 'email_share.html').read_text(encoding='utf-8')
        self.assertIn("js/vendor/purify.min.js", share_html)
        self.assertNotIn('cdn.jsdelivr.net', share_html)
        self.assertNotIn('unpkg.com', share_html)
        self.assertNotIn('fonts.googleapis.com', share_html)

        sidepanel_html = (ROOT_DIR / 'browser-extension' / 'sidepanel.html').read_text(encoding='utf-8')
        sidepanel_js = (ROOT_DIR / 'browser-extension' / 'sidepanel.js').read_text(encoding='utf-8')
        self.assertIn('src="purify.min.js"', sidepanel_html)
        self.assertIn('DOMPurify.sanitize', sidepanel_js)

    def test_docker_compose_safe_defaults_and_env_example(self):
        compose = (ROOT_DIR / 'docker-compose.yml').read_text(encoding='utf-8')
        self.assertIn('DOCKER_UPDATE_ENABLED=false', compose)
        uncommented_lines = [
            line.strip() for line in compose.splitlines()
            if line.strip() and not line.strip().startswith('#')
        ]
        self.assertFalse(any('/var/run/docker.sock' in line for line in uncommented_lines))

        env_example = (ROOT_DIR / '.env.example').read_text(encoding='utf-8')
        self.assertIn('SESSION_COOKIE_SECURE', env_example)
        self.assertIn('BLOCK_PRIVATE_OUTBOUND_HOSTS', env_example)
    def test_inline_onclick_handlers_use_escape_js_instead_of_escape_html(self):
        groups_js = (ROOT_DIR / 'static' / 'js' / 'index' / '02-groups.js').read_text(encoding='utf-8')
        shares_js = (ROOT_DIR / 'static' / 'js' / 'index' / '11-email-shares.js').read_text(encoding='utf-8')
        self.assertIn("handleRemoveAccountTag(event, ${Number(accountId)}, ${Number(tag.id)}, '${escapeJs(tag.name)}')", groups_js)
        self.assertNotIn("copyEmailShareUrl('${escapeHtml(", shares_js)
        self.assertIn("copyEmailShareUrl('${escapeJs(share.share_url || '')}')", shares_js)

    def test_extension_drops_undeclared_tabs_api(self):
        api_client = (ROOT_DIR / 'browser-extension' / 'api-client.js').read_text(encoding='utf-8')
        self.assertNotIn('chrome.tabs', api_client)
        self.assertNotIn('openConsoleWithLoginPage', api_client)

    def test_modern_workbench_split_pane_theme_and_ux_features(self):
        index_html = (ROOT_DIR / 'templates' / 'index.html').read_text(encoding='utf-8')
        layout_html = (ROOT_DIR / 'templates' / 'partials' / 'index' / 'layout.html').read_text(encoding='utf-8')
        utils_js = (ROOT_DIR / 'static' / 'js' / 'index' / '06-utils-oauth.js').read_text(encoding='utf-8')
        emails_js = (ROOT_DIR / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')

        # Inline split-pane reading view (no blocking emailDetailModal)
        self.assertNotIn('id="emailDetailModal"', index_html)
        self.assertNotIn('activeSkinStylesheet', index_html)
        self.assertIn('id="emailDetailPanel"', layout_html)
        self.assertIn('id="emailDetailBackBtn"', layout_html)

        # Dual theme toggle
        self.assertIn('id="themeToggleBtn"', layout_html)
        self.assertIn('onclick="toggleTheme()"', layout_html)

        # Instant email list search & unread filter
        self.assertIn('id="emailListSearchInput"', layout_html)
        self.assertIn('id="emailUnreadFilterBtn"', layout_html)
        self.assertIn('function toggleEmailUnreadFilter()', emails_js)
        self.assertIn('email-hover-actions', emails_js)

        # Command palette & keyboard shortcuts
        self.assertIn('id="commandPaletteModal"', index_html)
        self.assertIn('id="commandPaletteBtn"', layout_html)
        self.assertIn('function openCommandPalette()', utils_js)
        self.assertIn('navigateVisibleEmailByDelta', utils_js)

        # OTP extraction & one-click copy in list & detail
        self.assertIn('function extractVerificationCode(', utils_js)
        self.assertIn('email-otp-pill', emails_js)
        self.assertIn('email-detail-otp-banner', emails_js)

    def test_otp_extraction_runtime_accuracy(self):
        import subprocess
        utils_js = (ROOT_DIR / 'static' / 'js' / 'index' / '06-utils-oauth.js').read_text(encoding='utf-8')
        probe = (
            "const document = { addEventListener() {} }; const window = {};\n"
            + utils_js
            + "\nconst cases = ["
            + "['您的登录验证码', '您的验证码是 482910，5分钟内有效', '482910'],"
            + "['您的登录验证码', '您的验证码（10分钟内有效）：739201', '739201'],"
            + "['Sign-in verification', 'Your verification code is 903412 for login.', '903412'],"
            + "['Your temporary ChatGPT verification code', \"Enter this temporary verification code to continue: 956546 Please ignore this email if this wasn't you trying...\", '956546'],"
            + "['Your temporary ChatGPT verification code', '<div><h1>ChatGPT</h1><p>Enter this temporary verification code to continue:</p><div class=\"box\">956546</div><p>Sent to AaronSmith90638WX+nova0321@outlook.com</p></div>', '956546'],"
            + "['Huawei Cloud Account Registration', 'Verification code: 959298 (valid for 10 minutes). You are registering a Huawei Cloud account.', '959298'],"
            + "['Your verification code', 'Use this verification code to sign in (expires in 15 minutes): 123-456', '123456'],"
            + "['Google Verification', 'Your one-time code is G-842109. Do not share it.', '842109'],"
            + "['Account notice', '739104 is your security code.', '739104'],"
            + "['Verify your email', '<p>Click to verify or enter:</p><p>552819</p>', '552819'],"
            + "['CUN.AI邮箱验证邮件', '您好，你正在进行CUN.AI邮箱验证。\\n您的验证码为: 5689f3\\n验证码 10 分钟内有效，如果不是本人操作，请忽略。', '5689f3'],"
            + "['Hex Code', 'Your verification code: a9b4c2', 'a9b4c2'],"
            + "['SpaceXAI confirmation code: 153-528', 'Validate your email Hi, Thank you for creating a SpaceXAI account.', '153528'],"
            + "['Verify your email to claim $ 1.000000 额度 credit', 'One last step: verify your email Hi wtedi85dj8e, Thanks for signing up for CUN.AI.', ''],"
            + "['Welcome to RoboNeo', 'Welcome to RoboNeo Hi M1291063422, Welcome to RoboNeo', ''],"
            + "['Invoice 2026', 'Thank you for your payment of $1200 in 2026.', ''],"
            + "['Huawei Cloud, Your Easy Start to the Cloud Journey', 'Hello, welcome to Huawei Cloud. Your account AaronSmith90638WX has been created on 2026-11-24.', ''],"
            + "['获得真正的帮助，而不只是答案', '与 ChatGPT 一起学习、探索和成长。', ''],"
            + "];"
            + "for (const [s, b, expected] of cases) {"
            + "  const got = extractVerificationCode(s, b);"
            + "  if (got !== expected) { console.error('MISMATCH', s, expected, got); process.exit(1); }"
            + "}"
            + "console.log('OTP_OK');"
        )
        res = subprocess.run(['node', '-e', probe], capture_output=True, text=True, check=False)
        self.assertEqual(res.returncode, 0, msg=res.stderr + res.stdout)
        self.assertIn('OTP_OK', res.stdout)

    def test_removed_redundant_endpoints_return_404(self):
        client = email_management.app.test_client()
        with client.session_transaction() as sess:
            sess['logged_in'] = True
            with email_management.app.app_context():
                sess['login_session_version'] = email_management.get_login_session_version()
                sess[email_management.LOGIN_SESSION_EXPIRATION_KEY] = email_management.LOGIN_SESSION_PERMANENT_OPTION
        for path in (
            '/api/skins',
            '/api/docker-update/status',
            '/api/version-status',
            '/api/outlook-upload-accounts',
            '/api/accounts/batch-update-forwarding',
            '/api/settings/test-webdav-backup',
            '/api/oauth/auth-url',
        ):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 404, msg=f'Expected 404 for removed endpoint {path}, got {resp.status_code}')

    def test_graph_token_cache_and_singleflight_coalescing(self):
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor

        email_management.clear_mail_runtime_caches()
        call_count = 0
        count_lock = threading.Lock()

        class FakeTokenResp:
            status_code = 200
            def json(self):
                return {'access_token': 'cached-tok-1', 'expires_in': 3600}

        def slow_token_request(*args, **kwargs):
            nonlocal call_count
            with count_lock:
                call_count += 1
            time.sleep(0.05)
            return FakeTokenResp()

        with patch.object(email_management, 'request_graph_token_response', side_effect=slow_token_request):
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(email_management.get_access_token_graph_result, 'cid-sf', 'rt-sf')
                f2 = pool.submit(email_management.get_access_token_graph_result, 'cid-sf', 'rt-sf')
                r1, r2 = f1.result(), f2.result()
            r3 = email_management.get_access_token_graph_result('cid-sf', 'rt-sf')

        self.assertTrue(r1['success'])
        self.assertTrue(r2['success'])
        self.assertTrue(r3['success'])
        self.assertEqual(r1['access_token'], 'cached-tok-1')
        self.assertEqual(r2['access_token'], 'cached-tok-1')
        self.assertTrue(r3.get('cached'))
        self.assertEqual(call_count, 1, 'Concurrent + cached token requests should only call OAuth endpoint once')

    def test_graph_cached_token_401_invalidates_and_retries(self):
        email_management.clear_mail_runtime_caches()
        tokens = iter(['stale-tok', 'fresh-tok'])

        class FakeTokenResp:
            status_code = 200
            def __init__(self, tok):
                self._tok = tok
            def json(self):
                return {'access_token': self._tok, 'expires_in': 3600}

        class FakeGraphResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.text = str(payload)
            def json(self):
                return self._payload

        seen_auth = []
        def fake_get(url, headers=None, **kwargs):
            auth = (headers or {}).get('Authorization', '')
            seen_auth.append(auth)
            if auth == 'Bearer stale-tok':
                return FakeGraphResp(401, {'error': 'InvalidAuthenticationToken'})
            return FakeGraphResp(200, {'value': [{'id': 'm1'}]})

        with patch.object(email_management, 'request_graph_token_response', side_effect=lambda *a, **k: FakeTokenResp(next(tokens))), \
             patch.object(email_management, 'get_with_proxy_fallback', side_effect=fake_get):
            # Warm cache with stale-tok
            warm = email_management.get_access_token_graph_result('cid-401', 'rt-401')
            self.assertEqual(warm['access_token'], 'stale-tok')
            # Now get_emails_graph hits cached stale-tok -> 401 -> invalidates -> retries with fresh-tok
            res = email_management.get_emails_graph('cid-401', 'rt-401')

        self.assertTrue(res['success'])
        self.assertEqual(seen_auth, ['Bearer stale-tok', 'Bearer fresh-tok'])

    def test_graph_preferred_scope_cache_skips_failing_scope(self):
        email_management.clear_mail_runtime_caches()
        posted_scopes = []

        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.text = str(payload)
            def json(self):
                return self._payload

        def fake_post(url, data=None, **kwargs):
            scope = (data or {}).get('scope', '')
            posted_scopes.append(scope)
            if 'Mail.ReadWrite' in scope:
                return FakeResp(400, {'error': 'invalid_scope'})
            return FakeResp(200, {'access_token': 'scope-ok', 'expires_in': 3600})

        with patch.object(email_management, 'post_with_proxy_fallback', side_effect=fake_post):
            r1 = email_management.request_graph_token_response('cid-scope', 'rt-scope')
            self.assertEqual(r1.status_code, 200)
            first_call_count = len(posted_scopes)
            self.assertGreaterEqual(first_call_count, 2)
            r2 = email_management.request_graph_token_response('cid-scope', 'rt-scope')
            self.assertEqual(r2.status_code, 200)
            # Second call should succeed on the very first attempt using preferred scope
            self.assertEqual(len(posted_scopes), first_call_count + 1)

    def test_frontend_detail_cache_and_prefetch_contract(self):
        emails_js = (ROOT_DIR / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')
        self.assertIn('const emailDetailCache = new Map();', emails_js)
        self.assertIn('function fetchEmailDetailPayload(', emails_js)
        self.assertIn('function scheduleTopEmailsDetailPrefetch(', emails_js)
        self.assertIn('function handleEmailListPointerOver(', emails_js)
        self.assertIn('clearEmailDetailCacheForAccount(currentAccount);', emails_js)
        self.assertNotIn('executeDeleteEmails(', emails_js)

    def test_verify_reuses_token_cache_and_respects_imap_channel(self):
        email_management.clear_mail_runtime_caches()

        # 1. Graph channel: test_refresh_token warms access_token cache -> get_emails_graph makes 0 extra token requests
        class FakeResp:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
                self.headers = {}
                self.text = str(payload)
            def json(self):
                return self._payload

        token_calls = 0
        def fake_graph_token(*args, **kwargs):
            nonlocal token_calls
            token_calls += 1
            return FakeResp(200, {'access_token': 'warm-verify-tok', 'expires_in': 3600})

        account_graph = {
            'id': 101,
            'email': 'graph-verify@outlook.com',
            'client_id': 'cid-vg',
            'refresh_token': 'rt-vg',
            'account_type': 'outlook',
            'authorizationtype': 'graph',
            '_proxy_resolved': True,
            'proxy_url': '',
            'fallback_proxy_url_1': '',
            'fallback_proxy_url_2': '',
        }
        with patch.object(email_management, 'decrypt_data', side_effect=lambda v: v), \
             patch.object(email_management, 'request_graph_token_response', side_effect=fake_graph_token), \
             patch.object(email_management, 'get_with_proxy_fallback', return_value=FakeResp(200, {'value': []})):
            res_g = email_management.verify_one_account(account_graph, probe_imap=True)
        self.assertEqual(res_g['verify_status'], 'graph_ok')
        self.assertEqual(token_calls, 1, 'verify_one_account should reuse cached access_token for Graph inbox probe')

        # 2. IMAP channel: when test_refresh_token succeeds via imap, probe IMAP directly without calling Graph
        account_imap = dict(account_graph, id=102, email='imap-verify@outlook.com', authorizationtype='imap')
        with patch.object(email_management, 'decrypt_data', side_effect=lambda v: v), \
             patch.object(email_management, 'test_refresh_token', return_value=(True, None, '', 'imap')), \
             patch.object(email_management, 'get_emails_graph') as graph_probe_mock, \
             patch.object(email_management, 'get_emails_imap', return_value={'success': True, 'emails': []}) as imap_probe_mock:
            res_i = email_management.verify_one_account(account_imap, probe_imap=True)
        self.assertEqual(res_i['verify_status'], 'imap_ok')
        graph_probe_mock.assert_not_called()
        imap_probe_mock.assert_called_once()

    def test_verify_syncs_refresh_status_classifies_errors_and_supports_stop(self):
        # Error classifier check
        self.assertTrue(email_management.is_transient_mail_error('Connection timed out via proxy'))
        self.assertFalse(email_management.is_transient_mail_error('AADSTS70000: invalid_grant'))
        self.assertTrue(email_management.is_permanent_mail_auth_error('AADSTS70000: invalid_grant'))

        # Verify persistence syncs last_refresh_status & last_refresh_at
        app = email_management.app
        client = app.test_client()
        with app.app_context():
            email_management.init_db()
            db = email_management.get_db()
            db.execute("DELETE FROM accounts WHERE email = 'sync-verify@outlook.com'")
            cursor = db.execute(
                '''
                INSERT INTO accounts (email, password, client_id, refresh_token, group_id, status, account_type)
                VALUES ('sync-verify@outlook.com', '', 'cid', 'rt', 1, 'active', 'outlook')
                '''
            )
            account_id = int(cursor.lastrowid)
            db.commit()
            email_management.persist_verify_result(db, {
                'id': account_id,
                'email': 'sync-verify@outlook.com',
                'verify_status': 'graph_ok',
                'verify_imap_status': 'not_run',
                'error': '',
                'latency_ms': 120,
                'authorizationtype': 'graph',
            })
            db.commit()
            row = db.execute(
                'SELECT verify_status, last_refresh_status, last_refresh_at FROM accounts WHERE id = ?',
                (account_id,),
            ).fetchone()
            self.assertEqual(row['verify_status'], 'graph_ok')
            self.assertEqual(row['last_refresh_status'], 'success')
            self.assertIsNotNone(row['last_refresh_at'])
            session_version = email_management.get_login_session_version()

        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['login_session_version'] = session_version
            sess[email_management.LOGIN_SESSION_EXPIRATION_KEY] = email_management.LOGIN_SESSION_PERMANENT_OPTION

        # Stop endpoint check
        import threading
        task_id = 'test-stop-verify-task'
        stop_ev = threading.Event()
        with email_management.verify_tasks_lock:
            email_management.verify_tasks[task_id] = {
                'task_id': task_id,
                'status': 'running',
                'total': 10,
                'completed': 2,
                'network_error_count': 0,
                'results': [],
                'stop_event': stop_ev,
                'stop_requested': False,
                'created_at': 1e12,
                'updated_at': 1e12,
            }
        try:
            stop_resp = client.post(f'/api/accounts/verify-selected/{task_id}/stop')
            self.assertEqual(stop_resp.status_code, 200)
            self.assertTrue(stop_resp.get_json()['success'])
            self.assertTrue(stop_ev.is_set())
        finally:
            with email_management.verify_tasks_lock:
                email_management.verify_tasks.pop(task_id, None)

    def test_refresh_skip_recent_days_and_concurrency_settings(self):
        app = email_management.app
        client = app.test_client()
        with app.app_context():
            email_management.init_db()
            session_version = email_management.get_login_session_version()
        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['login_session_version'] = session_version
            sess[email_management.LOGIN_SESSION_EXPIRATION_KEY] = email_management.LOGIN_SESSION_PERMANENT_OPTION

        put_resp = client.put(
            '/api/settings',
            json={
                'refresh_concurrency': 12,
                'verify_concurrency': 10,
                'refresh_skip_recent_days': 7,
            },
        )
        self.assertEqual(put_resp.status_code, 200)
        self.assertTrue(put_resp.get_json()['success'])

        get_resp = client.get('/api/settings')
        settings = get_resp.get_json()['settings']
        self.assertEqual(settings['refresh_concurrency'], '12')
        self.assertEqual(settings['verify_concurrency'], '10')
        self.assertEqual(settings['refresh_skip_recent_days'], '7')

        from datetime import datetime, timedelta, timezone
        recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
        old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).strftime('%Y-%m-%d %H:%M:%S')
        sample_accounts = [
            {'id': 1, 'email': 'recent@outlook.com', 'last_refresh_status': 'success', 'last_refresh_at': recent_ts},
            {'id': 2, 'email': 'stale@outlook.com', 'last_refresh_status': 'success', 'last_refresh_at': old_ts},
            {'id': 3, 'email': 'failed@outlook.com', 'last_refresh_status': 'failed', 'last_refresh_at': recent_ts},
            {'id': 4, 'email': 'never@outlook.com', 'last_refresh_status': '', 'last_refresh_at': ''},
        ]
        to_refresh, skipped = email_management.filter_accounts_skip_recent_refresh(sample_accounts, 7)
        self.assertEqual([a['id'] for a in skipped], [1])
        self.assertEqual([a['id'] for a in to_refresh], [2, 3, 4])

    def test_live_task_progress_bar_and_concurrency_ui_contract(self):
        layout_html = (ROOT_DIR / 'templates' / 'partials' / 'index' / 'layout.html').read_text(encoding='utf-8')
        dialogs_html = (ROOT_DIR / 'templates' / 'partials' / 'index' / 'dialogs-management.html').read_text(encoding='utf-8')
        batch_js = (ROOT_DIR / 'static' / 'js' / 'index' / '10-batch-actions.js').read_text(encoding='utf-8')
        verify_js = (ROOT_DIR / 'static' / 'js' / 'index' / '13-verify.js').read_text(encoding='utf-8')

        self.assertIn('id="accountLiveTaskBar"', layout_html)
        self.assertIn('id="accountLiveTaskStopBtn"', layout_html)
        self.assertIn('onclick="stopActiveAccountBatchTask()"', layout_html)
        self.assertIn('id="refreshConcurrency"', dialogs_html)
        self.assertIn('id="verifyConcurrency"', dialogs_html)
        self.assertIn('id="refreshSkipRecentDays"', dialogs_html)
        self.assertIn('async function stopActiveAccountBatchTask()', batch_js)
        self.assertIn('setAccountBatchStopUrl(created.stop_url)', verify_js)

    def test_verify_retries_transient_oauth_and_probe_errors_automatically(self):
        account = {
            'id': 301,
            'email': 'flaky-verify@outlook.com',
            'client_id': 'cid-flaky',
            'refresh_token': 'rt-flaky',
            'account_type': 'outlook',
            'authorizationtype': 'graph',
            '_proxy_resolved': True,
            'proxy_url': '',
            'fallback_proxy_url_1': '',
            'fallback_proxy_url_2': '',
        }
        oauth_calls = []
        def flaky_oauth(*args, **kwargs):
            oauth_calls.append(1)
            if len(oauth_calls) == 1:
                return (False, 'Graph 刷新请求异常: Read timed out', '', '')
            return (True, None, '', 'graph')

        probe_calls = []
        def flaky_probe(*args, **kwargs):
            probe_calls.append(1)
            if len(probe_calls) == 1:
                return {'success': False, 'error': 'ConnectionResetError: Connection reset by peer'}
            return {'success': True, 'emails': []}

        with patch.object(email_management, 'VERIFY_TRANSIENT_RETRY_BACKOFF_SECONDS', 0.0), \
             patch.object(email_management, 'decrypt_data', side_effect=lambda v: v), \
             patch.object(email_management, 'test_refresh_token', side_effect=flaky_oauth), \
             patch.object(email_management, 'get_emails_graph', side_effect=flaky_probe):
            res = email_management.verify_one_account(account, probe_imap=True)

        self.assertEqual(res['verify_status'], 'graph_ok')
        self.assertEqual(len(oauth_calls), 2, 'Transient OAuth timeout should be retried once')
        self.assertEqual(len(probe_calls), 2, 'Transient Graph probe reset should be retried once')

    def test_run_verify_task_rechecks_network_failures_and_recovers(self):
        import threading
        app = email_management.app
        with app.app_context():
            email_management.init_db()
            db = email_management.get_db()
            db.execute("DELETE FROM accounts WHERE email IN ('recheck-ok@outlook.com', 'recheck-perm@outlook.com')")
            id_net = int(db.execute(
                "INSERT INTO accounts (email, password, client_id, refresh_token, group_id, status, account_type) VALUES ('recheck-ok@outlook.com', '', 'c1', 'r1', 1, 'active', 'outlook')"
            ).lastrowid)
            id_perm = int(db.execute(
                "INSERT INTO accounts (email, password, client_id, refresh_token, group_id, status, account_type) VALUES ('recheck-perm@outlook.com', '', 'c2', 'r2', 1, 'active', 'outlook')"
            ).lastrowid)
            db.commit()

        attempts = {id_net: 0, id_perm: 0}
        def fake_verify(account, probe_imap):
            aid = int(account['id'])
            attempts[aid] += 1
            if aid == id_net:
                if attempts[aid] == 1:
                    return {
                        'id': aid, 'email': account['email'], 'verify_status': 'oauth_failed',
                        'verify_imap_status': 'not_run', 'error': 'ProxyError: timed out',
                        'error_category': 'network', 'rotated_refresh_token': '',
                        'authorizationtype': 'graph', 'latency_ms': 100,
                    }
                return {
                    'id': aid, 'email': account['email'], 'verify_status': 'graph_ok',
                    'verify_imap_status': 'not_run', 'error': '',
                    'error_category': '', 'rotated_refresh_token': '',
                    'authorizationtype': 'graph', 'latency_ms': 90,
                }
            return {
                'id': aid, 'email': account['email'], 'verify_status': 'oauth_failed',
                'verify_imap_status': 'not_run', 'error': 'AADSTS70000: invalid_grant',
                'error_category': 'permanent', 'rotated_refresh_token': '',
                'authorizationtype': 'graph', 'latency_ms': 80,
            }

        task_id = 'test-recheck-pass2'
        with email_management.verify_tasks_lock:
            email_management.verify_tasks[task_id] = {
                'task_id': task_id, 'status': 'queued', 'total': 2, 'completed': 0,
                'network_error_count': 0, 'results': [], 'probe_imap': True,
                'stop_event': threading.Event(), 'stop_requested': False,
                'created_at': 1e12, 'updated_at': 1e12,
            }
        try:
            with patch.object(email_management, 'VERIFY_NETWORK_RECHECK_COOLDOWN_SECONDS', 0.0), \
                 patch.object(email_management, 'verify_one_account', side_effect=fake_verify):
                email_management.run_verify_task(task_id, [id_net, id_perm], probe_imap=True)
            with email_management.verify_tasks_lock:
                task = dict(email_management.verify_tasks[task_id])
            by_id = {r['id']: r for r in task['results']}
            self.assertEqual(task['status'], 'completed')
            self.assertEqual(attempts[id_net], 2, 'Network-failed account should be rechecked in Pass 2')
            self.assertEqual(attempts[id_perm], 1, 'Permanent invalid_grant account must NOT be rechecked')
            self.assertEqual(by_id[id_net]['verify_status'], 'graph_ok')
            self.assertEqual(by_id[id_perm]['verify_status'], 'oauth_failed')
            self.assertEqual(task['network_error_count'], 0)
            self.assertEqual(task['recheck_recovered_count'], 1)
            # Microsoft IMAP throttling ("AUTHENTICATE failed") must NOT be misclassified as permanent
            self.assertFalse(email_management.is_permanent_mail_auth_error('IMAP: AUTHENTICATE failed'))
            self.assertTrue(email_management.is_transient_mail_error('IMAP: AUTHENTICATE failed'))
        finally:
            with email_management.verify_tasks_lock:
                email_management.verify_tasks.pop(task_id, None)

    def test_verify_treats_aadsts50196_and_secondary_invalid_grant_as_retryable(self):
        loop_err = (
            '{"error": "invalid_grant", "error_description": '
            '"AADSTS50196: The server terminated an operation because it encountered a client request loop."}'
        )
        self.assertFalse(email_management.is_permanent_mail_auth_error(loop_err))
        self.assertTrue(email_management.is_transient_mail_error(loop_err))

        # IMAP-only account whose IMAP probe times out should NOT retry inline nor be marked permanent
        # when secondary Graph probe returns invalid_grant
        imap_calls = []

        def fake_imap(*_args, **_kwargs):
            imap_calls.append(1)
            return {'success': False, 'error': 'The read operation timed out'}

        account = {
            'id': 999,
            'email': 'imap-only@outlook.com',
            'client_id': 'cid',
            'refresh_token': email_management.encrypt_data('rt-val'),
            'account_type': 'outlook',
            'provider': 'outlook',
            'authorizationtype': 'imap',
            'proxy_url': '',
            'fallback_proxy_url_1': '',
            'fallback_proxy_url_2': '',
            '_proxy_resolved': True,
        }
        with patch.object(
            email_management,
            'test_refresh_token',
            return_value=(True, None, '', 'imap'),
        ), patch.object(
            email_management,
            'get_emails_imap',
            side_effect=fake_imap,
        ), patch.object(
            email_management,
            'get_emails_graph',
            return_value={'success': False, 'error': '{"error": "invalid_grant"}'},
        ):
            res = email_management.verify_one_account(account, probe_imap=True)

        self.assertEqual(res['verify_status'], 'receive_failed')
        self.assertEqual(res['error_category'], 'network')
        self.assertEqual(len(imap_calls), 1)

    def test_pooled_http_session_disables_cookie_persistence_to_prevent_aadsts50196(self):
        from requests.cookies import extract_cookies_to_jar
        from urllib3.response import HTTPResponse

        email_management._POOLED_HTTP_SESSIONS.clear()
        for is_direct in (False, True):
            session = email_management._get_pooled_http_session(is_direct=is_direct)
            req = email_management.requests.Request(
                'POST', 'https://login.microsoftonline.com/consumers/oauth2/v2.0/token'
            ).prepare()
            raw_resp = HTTPResponse(
                body=b'{}',
                headers={'Set-Cookie': 'fpc=poisoned_cookie_value; path=/; secure; HttpOnly'},
                status=200,
                preload_content=False,
            )
            extract_cookies_to_jar(session.cookies, req, raw_resp)
            self.assertEqual(len(session.cookies), 0)

    def test_close_imap_connection_skips_logout_on_error_and_timeout_scope_applies(self):
        class FakeImapConn:
            def __init__(self):
                self.logout_called = False
                self.shutdown_called = False
                self.timeout_set = None

                class _Sock:
                    def settimeout(s_self, val):
                        self.timeout_set = val

                self.sock = _Sock()

            def logout(self):
                self.logout_called = True

            def shutdown(self):
                self.shutdown_called = True

        err_conn = FakeImapConn()
        email_management.close_imap_connection(err_conn, had_error=True)
        self.assertTrue(err_conn.shutdown_called)
        self.assertFalse(err_conn.logout_called)

        ok_conn = FakeImapConn()
        email_management.close_imap_connection(ok_conn, had_error=False)
        self.assertEqual(ok_conn.timeout_set, 2.0)
        self.assertTrue(ok_conn.logout_called)

        default_timeout = email_management.get_effective_imap_timeout()
        with email_management.imap_timeout_scope(15.0):
            self.assertEqual(email_management.get_effective_imap_timeout(), 15.0)
        self.assertEqual(email_management.get_effective_imap_timeout(), default_timeout)

    def test_outlook_imap_batches_fetch_and_strips_html_head_for_otp_preview(self):
        html_raw = (
            b'From: ChatGPT <noreply@tm.openai.com>\r\n'
            b'To: user@outlook.com\r\n'
            b'Subject: Your temporary ChatGPT verification code\r\n'
            b'Content-Type: text/html; charset="utf-8"\r\n\r\n'
            b'<html><head><meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
            b'<title>Your temporary ChatGPT verification code</title>'
            b'<style>.hidden{display:none}</style></head>'
            b'<body><div>&#8203;Enter this temporary verification code to continue: '
            b'<strong>721358</strong>&nbsp;Please ignore this email.</div></body></html>'
        )
        msg = email_management.email.message_from_bytes(html_raw)
        preview = email_management.build_email_body_preview(msg)
        self.assertNotIn('<html', preview.lower())
        self.assertNotIn('<meta', preview.lower())
        self.assertIn('721358', preview)
        self.assertTrue(preview.startswith('Enter this temporary verification code to continue: 721358'))

        fetch_calls = []

        class FakeBatchImap:
            def authenticate(self, *_args, **_kwargs):
                return 'OK', [b'']

            def select(self, *_args, **_kwargs):
                return 'OK', [b'2']

            def search(self, *_args, **_kwargs):
                return 'OK', [b'1 2']

            def fetch(self, msg_set, query):
                fetch_calls.append((msg_set, query))
                return 'OK', [
                    (b'1 (INTERNALDATE "24-Nov-2026 13:20:00 +0000" RFC822 {100})', html_raw),
                    b')',
                    (b'2 (INTERNALDATE "24-Nov-2026 13:23:00 +0000" RFC822 {100})', html_raw),
                    b')',
                ]

            def logout(self):
                return 'BYE', [b'']

        with patch.object(
            email_management,
            'get_access_token_imap_result',
            return_value={'success': True, 'access_token': 'tok'},
        ), patch.object(
            email_management,
            'create_imap_connection',
            return_value=FakeBatchImap(),
        ):
            res = email_management.get_emails_imap_with_server(
                'user@outlook.com', 'cid', 'rt', folder='inbox', skip=0, top=20
            )

        self.assertTrue(res['success'])
        self.assertEqual(len(fetch_calls), 1)
        self.assertEqual(fetch_calls[0][0], b'2,1')
        self.assertEqual(len(res['emails']), 2)
        self.assertIn('721358', res['emails'][0]['body_preview'])
        self.assertNotIn('<head', res['emails'][0]['body_preview'].lower())

    def test_account_pin_and_batch_pin_apis_preserve_tag_sort_order(self):
        client = email_management.app.test_client()
        with email_management.app.app_context():
            email_management.init_db()
            db = email_management.get_db()
            cur = db.execute(
                '''INSERT INTO accounts (email, password, client_id, refresh_token, account_type, provider, group_id, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                ('pin-test-1@outlook.com', 'p', 'cid', 'rt', 'outlook', 'outlook', 1, 0),
            )
            acc1 = cur.lastrowid
            cur2 = db.execute(
                '''INSERT INTO accounts (email, password, client_id, refresh_token, account_type, provider, group_id, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                ('pin-test-2@outlook.com', 'p', 'cid', 'rt', 'outlook', 'outlook', 1, 0),
            )
            acc2 = cur2.lastrowid
            tag_id = email_management.add_tag('PinTag', '#2563eb')
            if tag_id:
                email_management.add_account_tag(acc1, tag_id)
            db.commit()

        with client.session_transaction() as sess:
            sess['logged_in'] = True
            sess['username'] = 'admin'

        try:
            r_pin = client.post(f'/api/accounts/{acc1}/pin', json={'pinned': True})
            self.assertEqual(r_pin.status_code, 200)
            p_pin = r_pin.get_json()
            self.assertTrue(p_pin['success'])
            self.assertTrue(p_pin['pinned'])
            self.assertGreaterEqual(p_pin['sort_order'], 2)

            # Unpinning a tagged account should fall back to sort_order=1 (not 0)
            r_unpin = client.post(f'/api/accounts/{acc1}/pin', json={'pinned': False})
            self.assertEqual(r_unpin.status_code, 200)
            p_unpin = r_unpin.get_json()
            self.assertTrue(p_unpin['success'])
            self.assertFalse(p_unpin['pinned'])
            if tag_id:
                self.assertEqual(p_unpin['sort_order'], 1)

            # Batch pin & unpin
            r_bp = client.post('/api/accounts/batch-pin', json={'account_ids': [acc1, acc2], 'pinned': True})
            self.assertEqual(r_bp.status_code, 200)
            self.assertEqual(r_bp.get_json()['updated_count'], 2)

            r_bu = client.post('/api/accounts/batch-pin', json={'account_ids': [acc2], 'pinned': False})
            self.assertEqual(r_bu.status_code, 200)
            with email_management.app.app_context():
                row2 = email_management.get_db().execute(
                    'SELECT sort_order FROM accounts WHERE id = ?', (acc2,)
                ).fetchone()
                self.assertEqual(row2['sort_order'], 0)
        finally:
            with email_management.app.app_context():
                db = email_management.get_db()
                db.execute('DELETE FROM accounts WHERE id IN (?, ?)', (acc1, acc2))
                db.commit()

    def test_contextual_account_toolbar_and_footer_contracts(self):
        layout_html = (ROOT_DIR / 'templates' / 'partials' / 'index' / 'layout.html').read_text(encoding='utf-8')
        self.assertIn('id="accountToolbarDefaultRow"', layout_html)
        self.assertIn('id="accountToolbarSelectionRow"', layout_html)
        self.assertIn('id="accountMasterSelectCheckbox"', layout_html)
        self.assertIn('id="accountCtxVerifyBtn"', layout_html)
        self.assertIn('id="accountCtxRefreshBtn"', layout_html)
        self.assertIn('id="accountActiveFiltersBar"', layout_html)
        self.assertIn('id="accountPanelFooter"', layout_html)
        self.assertGreater(
            layout_html.index('id="accountPageSizeContainer"'),
            layout_html.index('id="accountList"'),
        )


if __name__ == '__main__':
    unittest.main()
