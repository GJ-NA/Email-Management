import importlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


os.environ.setdefault('SECRET_KEY', 'test-secret-key')
if 'DATABASE_PATH' not in os.environ:
    _temp_dir = tempfile.mkdtemp(prefix='Email-Management-detail-error-tests-')
    os.environ['DATABASE_PATH'] = os.path.join(_temp_dir, 'test.db')
ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

email_management = importlib.import_module('email_management')


class EmailDetailErrorTests(unittest.TestCase):
    def setUp(self):
        self.app = email_management.app
        self.app.config['TESTING'] = True
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session['logged_in'] = True

        with self.app.app_context():
            email_management.init_db()
            db = email_management.get_db()
            db.execute('DELETE FROM retained_normal_mail_messages')
            db.execute('DELETE FROM account_aliases')
            db.execute('DELETE FROM account_tags')
            db.execute('DELETE FROM accounts')
            db.execute("DELETE FROM groups WHERE name NOT IN ('默认分组', '临时邮箱')")
            db.commit()
            added = email_management.add_account(
                'detail-error@example.com',
                'password',
                'client-id',
                'refresh-token',
                group_id=1,
                account_type='outlook',
                provider='outlook',
            )
            self.assertTrue(added)
            self.account = email_management.get_account_by_email('detail-error@example.com')

    def _graph_error(self, message='Graph 获取邮件详情失败', code='EMAIL_DETAIL_FETCH_FAILED', status=403):
        return email_management.build_error_payload(
            code,
            message,
            'GraphAPIError',
            status,
            {'error': {'code': 'ErrorAccessDenied', 'message': message}},
        )

    def _imap_error(self, message='IMAP 获取邮件详情失败', code='EMAIL_DETAIL_FETCH_FAILED', status=502):
        return email_management.build_error_payload(
            code,
            message,
            'IMAPFetchError',
            status,
            {'status': 'NO', 'message_id': 'msg-1'},
        )

    def test_graph_detail_token_failure_returns_structured_error(self):
        token_error = email_management.build_error_payload(
            'GRAPH_TOKEN_FAILED',
            '获取访问令牌失败',
            'GraphAPIError',
            400,
            {'error': 'invalid_grant'},
        )
        with patch.object(
            email_management,
            'get_access_token_graph_result',
            return_value={'success': False, 'error': token_error},
        ) as token_mock, patch.object(
            email_management,
            'get_email_detail_imap_result',
            return_value={'success': False, 'error': self._imap_error('IMAP fallback failed')},
        ) as imap_mock:
            response = self.client.get(
                '/api/email/detail-error@example.com/msg-1?method=graph&folder=inbox&id_mode=graph'
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertFalse(payload['success'])
        self.assertIsInstance(payload['error'], dict)
        self.assertTrue(payload['error'].get('message'))
        self.assertIn('graph', payload.get('details') or {})
        self.assertIn('imap_new', payload.get('details') or {})
        self.assertEqual(payload['details']['graph']['code'], 'GRAPH_TOKEN_FAILED')
        self.assertEqual(payload['details']['imap_new']['message'], 'IMAP fallback failed')
        token_mock.assert_called()
        imap_mock.assert_called()

    def test_graph_detail_http_failure_returns_structured_error_without_silent_none(self):
        class FakeResponse:
            status_code = 404

            def json(self):
                return {'error': {'code': 'ErrorItemNotFound', 'message': 'not found'}}

            @property
            def text(self):
                return '{"error":{"code":"ErrorItemNotFound"}}'

            @property
            def reason(self):
                return 'Not Found'

        with patch.object(
            email_management,
            'get_access_token_graph_result',
            return_value={'success': True, 'access_token': 'access-token'},
        ), patch.object(
            email_management,
            'get_with_proxy_fallback',
            return_value=FakeResponse(),
        ), patch.object(
            email_management,
            'get_email_detail_imap_result',
            return_value={'success': False, 'error': self._imap_error('IMAP also failed')},
        ):
            response = self.client.get(
                '/api/email/detail-error@example.com/missing-id?method=graph&folder=inbox'
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertFalse(payload['success'])
        self.assertIsInstance(payload['error'], dict)
        self.assertEqual(payload['details']['graph']['code'], 'EMAIL_DETAIL_FETCH_FAILED')
        self.assertEqual(payload['details']['graph']['status'], 404)
        self.assertEqual(payload['details']['imap_new']['message'], 'IMAP also failed')

    def test_graph_failure_imap_success_returns_detail(self):
        email_detail = {
            'id': 'msg-1',
            'subject': 'IMAP recovered',
            'from': 'sender@example.com',
            'to': 'detail-error@example.com',
            'cc': '',
            'date': '2026-07-25T01:00:00Z',
            'body': '<p>body</p>',
            'body_type': 'html',
            'attachments': [],
        }
        with patch.object(
            email_management,
            'get_email_detail_graph_result',
            return_value={'success': False, 'error': self._graph_error()},
        ) as graph_mock, patch.object(
            email_management,
            'get_email_detail_imap_result',
            return_value={'success': True, 'email': email_detail},
        ) as imap_mock:
            response = self.client.get(
                '/api/email/detail-error@example.com/msg-1?method=graph&folder=inbox&id_mode=uid'
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload['success'])
        self.assertEqual(payload['email']['subject'], 'IMAP recovered')
        graph_mock.assert_called_once()
        imap_mock.assert_called_once()

    def test_both_protocols_fail_returns_attempt_details(self):
        with patch.object(
            email_management,
            'get_email_detail_graph_result',
            return_value={'success': False, 'error': self._graph_error('Graph denied')},
        ), patch.object(
            email_management,
            'get_email_detail_imap_result',
            return_value={'success': False, 'error': self._imap_error('IMAP timeout')},
        ):
            response = self.client.get(
                '/api/email/detail-error@example.com/msg-1?method=graph&folder=inbox'
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error']['message'], 'IMAP timeout')
        self.assertEqual(payload['details']['graph']['message'], 'Graph denied')
        self.assertEqual(payload['details']['imap_new']['message'], 'IMAP timeout')
        self.assertEqual(set(payload.get('attempted') or []), {'graph', 'imap_new'})

    def test_imap_only_method_skips_graph_and_returns_structured_error(self):
        with patch.object(
            email_management,
            'get_email_detail_graph_result',
        ) as graph_mock, patch.object(
            email_management,
            'get_email_detail_imap_result',
            return_value={'success': False, 'error': self._imap_error('IMAP only failed')},
        ):
            response = self.client.get(
                '/api/email/detail-error@example.com/msg-1?method=imap&folder=inbox&id_mode=uid'
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertFalse(payload['success'])
        self.assertEqual(payload['error']['message'], 'IMAP only failed')
        self.assertEqual(payload['details']['imap_new']['message'], 'IMAP only failed')
        self.assertNotIn('graph', payload.get('details') or {})
        graph_mock.assert_not_called()

    def test_legacy_get_email_detail_graph_still_returns_none_on_failure(self):
        with patch.object(
            email_management,
            'get_email_detail_graph_result',
            return_value={'success': False, 'error': self._graph_error()},
        ):
            detail = email_management.get_email_detail_graph(
                'client-id', 'refresh-token', 'msg-1'
            )
        self.assertIsNone(detail)

    def test_legacy_get_email_detail_imap_still_returns_none_on_failure(self):
        with patch.object(
            email_management,
            'get_email_detail_imap_result',
            return_value={'success': False, 'error': self._imap_error()},
        ):
            detail = email_management.get_email_detail_imap(
                'detail-error@example.com',
                'client-id',
                'refresh-token',
                'msg-1',
            )
        self.assertIsNone(detail)

    def test_imap_detail_retries_transport_error_once_then_succeeds(self):
        transport_error = email_management.build_mail_fetch_error(
            TimeoutError('timed out'),
            proxy_url='socks5://127.0.0.1:1080',
            operation='获取邮件详情',
            legacy_code='EMAIL_DETAIL_FETCH_FAILED',
            legacy_message='获取邮件详情失败',
            legacy_status=500,
        )
        email_detail = {
            'id': 'msg-1',
            'subject': 'Recovered after retry',
            'from': 'sender@example.com',
            'to': 'detail-error@example.com',
            'cc': '',
            'date': '2026-07-25T01:00:00Z',
            'body': '<p>body</p>',
            'body_type': 'html',
            'attachments': [],
        }
        with patch.object(
            email_management,
            '_get_email_detail_imap_result_once',
            side_effect=[
                {'success': False, 'error': transport_error},
                {'success': True, 'email': email_detail},
            ],
        ) as once_mock, patch.object(email_management.time, 'sleep') as sleep_mock:
            result = email_management.get_email_detail_imap_result(
                'detail-error@example.com',
                'client-id',
                'refresh-token',
                'msg-1',
            )

        self.assertTrue(result['success'])
        self.assertEqual(result['email']['subject'], 'Recovered after retry')
        self.assertTrue(result.get('retried'))
        self.assertEqual(result.get('attempts'), 2)
        self.assertEqual(once_mock.call_count, 2)
        sleep_mock.assert_called_once()

    def test_imap_detail_does_not_retry_auth_errors(self):
        auth_error = email_management.build_error_payload(
            'IMAP_AUTH_FAILED',
            'IMAP 认证失败',
            'IMAPAuthError',
            401,
            '',
        )
        with patch.object(
            email_management,
            '_get_email_detail_imap_result_once',
            return_value={'success': False, 'error': auth_error},
        ) as once_mock, patch.object(email_management.time, 'sleep') as sleep_mock:
            result = email_management.get_email_detail_imap_result(
                'detail-error@example.com',
                'client-id',
                'refresh-token',
                'msg-1',
            )

        self.assertFalse(result['success'])
        self.assertEqual(result['error']['code'], 'IMAP_AUTH_FAILED')
        self.assertEqual(result['error'].get('attempts'), 1)
        self.assertFalse(result['error'].get('retried'))
        self.assertEqual(once_mock.call_count, 1)
        sleep_mock.assert_not_called()

    def test_imap_detail_retries_transport_error_then_returns_annotated_failure(self):
        transport_error = email_management.build_mail_fetch_error(
            ConnectionError('connection refused'),
            proxy_url='',
            operation='获取邮件详情',
            legacy_code='EMAIL_DETAIL_FETCH_FAILED',
            legacy_message='获取邮件详情失败',
            legacy_status=500,
        )
        with patch.object(
            email_management,
            '_get_email_detail_imap_result_once',
            return_value={'success': False, 'error': transport_error},
        ) as once_mock, patch.object(email_management.time, 'sleep') as sleep_mock:
            result = email_management.get_email_detail_imap_result(
                'detail-error@example.com',
                'client-id',
                'refresh-token',
                'msg-1',
            )

        self.assertFalse(result['success'])
        self.assertEqual(result['error'].get('attempts'), 2)
        self.assertTrue(result['error'].get('retried'))
        self.assertTrue(result['error'].get('retryable'))
        self.assertEqual(once_mock.call_count, 2)
        sleep_mock.assert_called_once()

    def test_email_detail_reader_allows_vertical_scrolling_without_iframe_growth_loop(self):
        repo_root = Path(__file__).resolve().parents[1]
        css_text = (repo_root / 'static' / 'css' / 'index' / '05-email-content.css').read_text(encoding='utf-8')
        js_text = (repo_root / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')

        sheet_start = css_text.index('.email-detail-sheet {')
        sheet_block = css_text[sheet_start:css_text.index('}', sheet_start)]
        self.assertIn('overflow-y: auto;', sheet_block)
        self.assertNotIn('overflow: hidden;', sheet_block)
        self.assertIn('min-height: 0;', sheet_block)

        self.assertIn('function measureIframeContentHeight(iframe)', js_text)
        self.assertIn('detailSheet.scrollTop = 0;', js_text)
        self.assertNotIn('html.clientHeight,\n', js_text)


if __name__ == '__main__':
    unittest.main()
