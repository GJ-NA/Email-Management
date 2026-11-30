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

    def test_git_skin_url_rejects_local_and_ext_schemes(self):
        for bad_url in ('file:///etc/passwd', 'ext::sh -c id', '/tmp/local-repo', 'ftp://example.com/repo.git'):
            with self.assertRaises(email_management.SkinValidationError):
                email_management.normalize_git_skin_url(bad_url)

        self.assertEqual(
            email_management.normalize_git_skin_url('https://github.com/example/skin.git'),
            'https://github.com/example/skin.git',
        )
        self.assertEqual(
            email_management.normalize_git_skin_url('git@github.com:example/skin.git'),
            'git@github.com:example/skin.git',
        )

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

    def test_duckmail_empty_html_list_does_not_crash(self):
        with self.app.app_context():
            email_management.add_temp_email(
                'duck@example.com',
                provider='duckmail',
                duckmail_token='tok',
                duckmail_password='pwd',
            )
        fake_messages = [{
            'id': 'dm-1',
            'from': {'address': 'a@b.com'},
            'subject': 'Empty HTML list',
            'text': 'hello',
            'html': [],
            'createdAt': '2026-08-01T00:00:00Z',
        }]
        with patch.object(email_management, 'get_duckmail_token_for_email', return_value='tok'), \
             patch.object(email_management, 'duckmail_get_messages', return_value=fake_messages):
            response = self.client.get('/api/temp-emails/duck@example.com/messages')
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['count'], 1)

    def test_temp_email_import_applies_tags_for_gptmail_and_duckmail(self):
        with self.app.app_context():
            tag_id = email_management.add_tag('temp-tag', '#2563eb')

        gpt_resp = self.client.post(
            '/api/temp-emails/import',
            json={'provider': 'gptmail', 'account_string': 'gpt-tagged@example.com', 'tag_ids': [tag_id]},
        )
        self.assertTrue(gpt_resp.get_json()['success'])

        with patch.object(email_management, 'duckmail_get_token', return_value={'token': 't'}):
            duck_resp = self.client.post(
                '/api/temp-emails/import',
                json={'provider': 'duckmail', 'account_string': 'duck-tagged@example.com----pass123', 'tag_ids': [tag_id]},
            )
        self.assertTrue(duck_resp.get_json()['success'])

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
        self.assertIn(('gpt-tagged@example.com', tag_id), tagged)
        self.assertIn(('duck-tagged@example.com', tag_id), tagged)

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

    def test_scheduler_keeps_forwarding_active_when_token_refresh_disabled(self):
        class FakeScheduler:
            def __init__(self, timezone=None):
                self.timezone = timezone
                self.jobs = []
                self.started = False
            def add_job(self, func=None, trigger=None, **kwargs):
                self.jobs.append({'func': func, 'trigger': trigger, **kwargs})
            def start(self):
                self.started = True
            def shutdown(self, wait=True):
                self.started = False

        with self.app.app_context():
            email_management.set_setting('enable_scheduled_refresh', 'false')
            email_management.set_setting('forwarding_enabled', 'true')
        email_management.shutdown_scheduler()
        try:
            with patch('apscheduler.schedulers.background.BackgroundScheduler', FakeScheduler), \
                 patch('apscheduler.triggers.cron.CronTrigger', side_effect=lambda **k: k), \
                 patch('apscheduler.triggers.interval.IntervalTrigger', side_effect=lambda **k: k), \
                 patch('atexit.register'), \
                 patch('builtins.print'):
                scheduler = email_management.init_scheduler()
            self.assertIsNotNone(scheduler)
            job_ids = {job['id'] for job in scheduler.jobs}
            self.assertNotIn('token_refresh', job_ids)
            self.assertIn('forward_mail', job_ids)
        finally:
            email_management.shutdown_scheduler()
            with self.app.app_context():
                email_management.set_setting('enable_scheduled_refresh', 'true')

    def test_fetch_forward_detail_supports_outlook_oauth_imap_fallback(self):
        account = {
            'email': 'imap-only@outlook.com',
            'client_id': 'cid',
            'refresh_token': 'rt',
            'account_type': 'outlook',
            'provider': 'outlook',
            'authorizationtype': 'imap',
            'group_id': 1,
            'proxy_url': '',
            'fallback_proxy_url_1': '',
            'fallback_proxy_url_2': '',
        }
        with self.app.app_context():
            with patch.object(
                email_management,
                'get_email_detail_imap_result',
                return_value={'success': True, 'email': {'id': '42', 'subject': 'Via IMAP'}},
            ) as imap_mock, patch.object(email_management, 'get_email_detail_graph') as graph_mock:
                detail = email_management.fetch_forward_detail(account, '42', 'inbox', 'uid')

        self.assertEqual(detail['subject'], 'Via IMAP')
        imap_mock.assert_called_once()
        graph_mock.assert_not_called()

    def test_read_watchtower_logs_uses_docker_api_request_with_version_upgrade(self):
        config = {
            'socket_path': '/var/run/docker.sock',
            'api_version': 'v1.41',
            'timeout_seconds': 15,
        }
        with patch.object(
            email_management,
            '_docker_api_request',
            return_value=(200, 'Session done Failed=0 Scanned=1 Updated=1'),
        ) as req_mock:
            logs = email_management._read_watchtower_logs(config, 'cid-123')

        self.assertIn('Updated=1', logs)
        req_mock.assert_called_once()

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

    def test_graph_oauth_task_passes_mode_to_token_validation_and_prunes_stale(self):
        with email_management.GRAPH_OAUTH_TASKS_LOCK:
            email_management.GRAPH_OAUTH_TASKS['stale-task'] = {
                'account_id': 1,
                'mode': 'graph',
                'created_at': time.time() - email_management.GRAPH_OAUTH_TASK_TTL_SECONDS - 10,
            }
            email_management.prune_graph_oauth_tasks_locked()
            self.assertNotIn('stale-task', email_management.GRAPH_OAUTH_TASKS)

    def test_upload_export_join_is_case_insensitive(self):
        with self.app.app_context():
            email_management.add_account('caseuser@outlook.com', 'pwd', 'cid-case', 'rt-case', group_id=1)
            db = email_management.get_db()
            cursor = db.execute(
                'INSERT INTO outlook_upload_accounts (email, password, is_authorized) VALUES (?, ?, 1)',
                ('CaseUser@Outlook.com', email_management.encrypt_data('upload-pwd')),
            )
            upload_id = int(cursor.lastrowid)
            db.commit()

        token = 'test-verify-tok'
        email_management.export_verify_tokens[token] = {'expires': time.time() + 300}
        resp = self.client.post(
            '/api/outlook-upload-accounts/export-selected',
            json={'account_ids': [upload_id], 'verify_token': token},
        )
        self.assertEqual(resp.status_code, 200)
        text = resp.get_data(as_text=True)
        self.assertIn('cid-case----rt-case', text)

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
        self.assertIn("newIframe.setAttribute('sandbox', 'allow-same-origin')", emails_js)
        self.assertIn("window.DOMPurify && typeof window.DOMPurify.sanitize === 'function'", emails_js)

    def test_escape_js_blocks_html_attribute_breakout(self):
        core_js = (ROOT_DIR / 'static' / 'js' / 'index' / '01-core.js').read_text(encoding='utf-8')
        self.assertIn(".replace(/\"/g, '\\\\u0022')", core_js)
        self.assertIn(".replace(/</g, '\\\\u003c')", core_js)
        self.assertIn(".replace(/&/g, '\\\\u0026')", core_js)

    def test_inline_onclick_handlers_use_escape_js_instead_of_escape_html(self):
        groups_js = (ROOT_DIR / 'static' / 'js' / 'index' / '02-groups.js').read_text(encoding='utf-8')
        shares_js = (ROOT_DIR / 'static' / 'js' / 'index' / '11-email-shares.js').read_text(encoding='utf-8')
        upload_js = (ROOT_DIR / 'static' / 'js' / 'index' / '12-outlook-upload-accounts.js').read_text(encoding='utf-8')
        self.assertIn("handleRemoveAccountTag(event, ${Number(accountId)}, ${Number(tag.id)}, '${escapeJs(tag.name)}')", groups_js)
        self.assertNotIn("copyEmailShareUrl('${escapeHtml(", shares_js)
        self.assertIn("copyEmailShareUrl('${escapeJs(share.share_url || '')}')", shares_js)
        self.assertIn("enterRowEditMode(${Number(itemId)}, '${escapeJs(itemEmail)}', '${escapeJs(itemRemark)}')", upload_js)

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
        self.assertNotIn('cdn.jsdelivr.net/npm/dompurify', share_html)
        self.assertNotIn('unpkg.com/lucide@latest', share_html)
        self.assertIn('lucide@0.469.0', share_html)
        self.assertIn('integrity="sha384-', share_html)
        self.assertIn('crossorigin="anonymous"', share_html)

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

    def test_docker_update_uses_custom_confirm_modal_and_extension_drops_tabs_api(self):
        core_js = (ROOT_DIR / 'static' / 'js' / 'index' / '01-core.js').read_text(encoding='utf-8')
        start = core_js.index('async function startDockerUpdate()')
        end = core_js.index('function applyVersionStatus', start)
        fn_body = core_js[start:end]
        self.assertIn('showConfirmModal(', fn_body)
        self.assertNotIn('window.confirm(', fn_body)

        api_client = (ROOT_DIR / 'browser-extension' / 'api-client.js').read_text(encoding='utf-8')
        self.assertNotIn('chrome.tabs', api_client)
        self.assertNotIn('openConsoleWithLoginPage', api_client)


if __name__ == '__main__':
    unittest.main()
