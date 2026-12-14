"""Token refresh, SSE ticket streams, proxy/scope failover, log pagination, and account verification."""

import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import patch


def _sqlite_row(**values):
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    cols = ', '.join(f'? AS {k}' for k in values)
    try:
        return conn.execute(f'SELECT {cols}', tuple(values.values())).fetchone()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Refreshable detection, POP3 skipping, and skip-recent filtering
# ---------------------------------------------------------------------------

def test_refreshable_detection_and_pop3_skip_and_recent_filter(app_mod, client, seed_account):
    assert app_mod.is_outlook_refreshable_account(None) is False
    assert app_mod.is_outlook_refreshable_account({'account_type': 'outlook', 'status': 'active'}) is True
    assert app_mod.is_outlook_refreshable_account({'account_type': 'imap', 'status': 'active'}) is False
    assert app_mod.is_outlook_refreshable_account({'account_type': 'outlook', 'status': 'disabled'}) is False
    assert app_mod.is_outlook_refreshable_account(_sqlite_row(account_type='outlook', status='active')) is True
    assert app_mod.is_outlook_refreshable_account(_sqlite_row(account_type='outlook', status='inactive')) is False

    pop_acc = seed_account(
        'pop-refresh@163.com', account_type='pop3', provider='163',
        imap_host='pop.163.com', imap_port=995, imap_password='auth-code', client_id='', refresh_token='',
    )
    single = client.post(f"/api/accounts/{pop_acc['id']}/refresh").get_json()
    assert single['success'] is False and 'POP3' in single['error']
    selected = client.post('/api/accounts/refresh-selected', json={'account_ids': [pop_acc['id']]}).get_json()
    assert selected['success'] is True and selected['skipped_count'] == 1 and selected['failed_count'] == 0

    recent_ts = (datetime.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
    old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).strftime('%Y-%m-%d %H:%M:%S')
    to_refresh, skipped = app_mod.filter_accounts_skip_recent_refresh([
        {'id': 1, 'email': 'recent@outlook.com', 'last_refresh_status': 'success', 'last_refresh_at': recent_ts},
        {'id': 2, 'email': 'stale@outlook.com', 'last_refresh_status': 'success', 'last_refresh_at': old_ts},
        {'id': 3, 'email': 'failed@outlook.com', 'last_refresh_status': 'failed', 'last_refresh_at': recent_ts},
        {'id': 4, 'email': 'never@outlook.com', 'last_refresh_status': '', 'last_refresh_at': ''},
    ], 7)
    assert [a['id'] for a in skipped] == [1]
    assert [a['id'] for a in to_refresh] == [2, 3, 4]


# ---------------------------------------------------------------------------
# Single refresh: proxy failover, scope fallback, and token rotation
# ---------------------------------------------------------------------------

def test_single_refresh_proxy_failover_scope_fallback_and_rotation(app_mod, client, seed_group, seed_account):
    gid = seed_group(
        '代理刷新组',
        proxy_url='socks5://127.0.0.1:1080',
        fallback_proxy_url_1='http://127.0.0.1:7891',
        fallback_proxy_url_2='direct',
    )
    acc = seed_account('proxy-refresh@outlook.com', group_id=gid)

    class OkResp:
        status_code = 200
        def __init__(self, payload): self._payload = payload
        def json(self): return self._payload

    e1 = app_mod.requests.exceptions.ConnectionError('socks unreachable')
    e2 = app_mod.requests.exceptions.ProxyError('http proxy failed')
    with patch.object(app_mod.requests, 'request', side_effect=[e1, e2, OkResp({'access_token': 'tok', 'refresh_token': 'rot-1'})]) as req_m:
        resp = client.post(f"/api/accounts/{acc['id']}/refresh").get_json()
    assert resp['success'] is True and req_m.call_count == 3
    assert req_m.call_args_list[0].kwargs['proxies']['https'] == 'socks5://127.0.0.1:1080'
    assert req_m.call_args_list[1].kwargs['proxies']['https'] == 'http://127.0.0.1:7891'
    assert req_m.call_args_list[2].kwargs['proxies'] == {'http': None, 'https': None, 'all': None}
    with app_mod.app.app_context():
        assert app_mod.get_account_by_id(acc['id'])['refresh_token'] == 'rot-1'

    # AADSTS90023 cascades through delegated scopes -> .default -> omitted scope.
    class ErrResp:
        status_code = 400
        def json(self): return {'error': 'invalid_request', 'error_description': 'AADSTS90023: No applicable permissions.'}

    with patch.object(app_mod.requests, 'request', side_effect=[ErrResp(), ErrResp(), ErrResp(), OkResp({'access_token': 'tok', 'refresh_token': 'rot-2'})]) as scope_m:
        resp2 = client.post(f"/api/accounts/{acc['id']}/refresh").get_json()
    assert resp2['success'] is True
    datas = [c.kwargs['data'] for c in scope_m.call_args_list]
    assert datas[2]['scope'] == 'https://graph.microsoft.com/.default'
    assert 'scope' not in datas[3]
    with app_mod.app.app_context():
        assert app_mod.get_account_by_id(acc['id'])['refresh_token'] == 'rot-2'


# ---------------------------------------------------------------------------
# SSE ticket endpoints (POST-only) and refresh log/status queries
# ---------------------------------------------------------------------------

def test_sse_refresh_endpoints_require_post_and_status_list_filters(app_mod, client, seed_group, seed_account):
    for route in ('/api/accounts/refresh-all', '/api/accounts/refresh-failed-stream', '/api/accounts/trigger-scheduled-refresh'):
        assert client.get(route).status_code == 405

    init = client.post('/api/accounts/refresh-all')
    assert init.status_code == 200
    data = init.get_json()
    assert data['success'] is True and data['stream_url'].startswith('/api/accounts/refresh-stream/')

    # Status list filtering and invalid group_id validation.
    gid = seed_group('刷新目标分组')
    a_fail = seed_account('rf-fail@example.com', group_id=gid)
    a_ok = seed_account('rf-ok@example.com', group_id=1)
    with app_mod.app.app_context():
        db = app_mod.get_db()
        db.execute("UPDATE accounts SET last_refresh_status = 'failed' WHERE id = ?", (a_fail['id'],))
        db.execute("UPDATE accounts SET last_refresh_status = 'success' WHERE id = ?", (a_ok['id'],))
        db.commit()

    filtered = client.get(f'/api/accounts/refresh-status-list?group_id={gid}&status=failed').get_json()
    assert filtered['success'] is True and [i['id'] for i in filtered['items']] == [a_fail['id']]
    assert client.get('/api/accounts/refresh-status-list?group_id=invalid').status_code == 400

    # Global refresh logs clamp huge/negative limits cleanly.
    logs = client.get('/api/accounts/refresh-logs?limit=999999&offset=-5').get_json()
    assert logs['success'] is True and isinstance(logs['logs'], list)


# ---------------------------------------------------------------------------
# Account verification: IMAP, 163 POP3 fallback, token reuse, retries, pass-2
# ---------------------------------------------------------------------------

def test_verify_plain_imap_163_pop3_fallback_and_concurrency_bounds(app_mod):
    plain = {
        'id': 7, 'email': 'imap@example.com', 'password': 'legacy-password',
        'client_id': '', 'refresh_token': '', 'account_type': 'imap',
        'provider': 'custom', 'imap_host': 'imap.example.com', 'imap_port': 993, 'imap_password': '',
    }
    with patch.object(app_mod, 'decrypt_data', side_effect=lambda v: v), \
            patch.object(app_mod, 'get_emails_imap_generic', return_value={'success': True}) as imap_m, \
            patch.object(app_mod, 'test_refresh_token') as rt_m:
        res = app_mod.verify_one_account(plain, probe_imap=True)
    assert res['verify_status'] == 'imap_password_ok' and res['verify_imap_status'] == 'ok'
    rt_m.assert_not_called() and imap_m.assert_called_once()

    acc_163 = {
        'id': 8, 'email': 'u@163.com', 'password': '', 'client_id': '', 'refresh_token': '',
        'account_type': 'imap', 'provider': '163', 'imap_host': 'imap.163.com', 'imap_port': 993,
        'imap_password': 'auth-code', 'proxy_url': '', 'fallback_proxy_url_1': '', 'fallback_proxy_url_2': '',
    }
    with patch.object(app_mod, 'decrypt_data', side_effect=lambda v: v), \
            patch.object(app_mod, 'get_emails_imap_generic', return_value={'success': False, 'error_code': 'IMAP_AUTH_FAILED', 'error': {'code': 'IMAP_AUTH_FAILED', 'message': 'fail'}}), \
            patch.object(app_mod, 'get_emails_pop3', return_value={'success': True, 'emails': [], 'method': 'POP3'}):
        res_163 = app_mod.verify_one_account(acc_163, probe_imap=True)
    assert res_163['verify_status'] == 'pop3_password_ok' and res_163['detected_account_type'] == 'pop3'

    # Bounded concurrency & POP3 filter clauses.
    with patch.dict(os.environ, {'VERIFY_CONCURRENCY': 'bad'}):
        assert app_mod.get_verify_max_workers() == 8
    with patch.dict(os.environ, {'VERIFY_CONCURRENCY': '99'}):
        assert app_mod.get_verify_max_workers() == 16
    with patch.dict(os.environ, {'VERIFY_CONCURRENCY': '0'}):
        assert app_mod.get_verify_max_workers() == 1

    ok_clause, _ = app_mod.build_account_verify_status_filter_clause('email_ok')
    _, inv_params = app_mod.build_account_verify_status_filter_clause('invalid')
    assert 'pop3_password_ok' in ok_clause and 'pop3_password_failed' in inv_params


def test_verify_reuses_token_cache_retries_transient_and_pass2_rechecks(app_mod, client, seed_group, seed_account):
    # 1. Graph channel reuses warmed token cache (only 1 OAuth call).
    class FakeResp:
        def __init__(self, status, payload):
            self.status_code, self._payload, self.headers, self.text = status, payload, {}, str(payload)
        def json(self): return self._payload

    tok_calls = 0
    def fake_tok(*_a, **_kw):
        nonlocal tok_calls
        tok_calls += 1
        return FakeResp(200, {'access_token': 'warm-tok', 'expires_in': 3600})

    acc_g = {
        'id': 101, 'email': 'gv@outlook.com', 'client_id': 'cid-vg', 'refresh_token': 'rt-vg',
        'account_type': 'outlook', 'authorizationtype': 'graph', '_proxy_resolved': True,
        'proxy_url': '', 'fallback_proxy_url_1': '', 'fallback_proxy_url_2': '',
    }
    with patch.object(app_mod, 'decrypt_data', side_effect=lambda v: v), \
            patch.object(app_mod, 'request_graph_token_response', side_effect=fake_tok), \
            patch.object(app_mod, 'get_with_proxy_fallback', return_value=FakeResp(200, {'value': []})):
        assert app_mod.verify_one_account(acc_g, probe_imap=True)['verify_status'] == 'graph_ok'
    assert tok_calls == 1

    # 2. Error classification: AADSTS50196 & IMAP AUTHENTICATE throttle are transient; invalid_grant is permanent.
    loop_err = '{"error": "invalid_grant", "error_description": "AADSTS50196: client request loop."}'
    assert app_mod.is_transient_mail_error(loop_err) is True and app_mod.is_permanent_mail_auth_error(loop_err) is False
    assert app_mod.is_transient_mail_error('IMAP: AUTHENTICATE failed') is True
    assert app_mod.is_permanent_mail_auth_error('AADSTS70000: invalid_grant') is True

    # 3. load_verify_accounts expands {mail} group proxy template.
    gid = seed_group('验活代理组', proxy_url='socks5h://pool.{mail}:pass@127.0.0.1:1080')
    a_net = seed_account('Alice.Smith@outlook.com', group_id=gid)
    a_perm = seed_account('perm-fail@outlook.com', group_id=1)
    loaded = app_mod.load_verify_accounts([a_net['id']])
    assert loaded[0]['proxy_url'] == 'socks5h://pool.alicesmith:pass@127.0.0.1:1080'

    # 4. Pass-2 rechecks only network failures (never permanent invalid_grant) & syncs refresh status.
    attempts = {a_net['id']: 0, a_perm['id']: 0}
    def fake_verify(account, _probe):
        aid = int(account['id'])
        attempts[aid] += 1
        if aid == a_net['id']:
            if attempts[aid] == 1:
                return {'id': aid, 'email': account['email'], 'verify_status': 'oauth_failed', 'verify_imap_status': 'not_run',
                        'error': 'ProxyError: timed out', 'error_category': 'network', 'rotated_refresh_token': '',
                        'authorizationtype': 'graph', 'latency_ms': 100}
            return {'id': aid, 'email': account['email'], 'verify_status': 'graph_ok', 'verify_imap_status': 'not_run',
                    'error': '', 'error_category': '', 'rotated_refresh_token': '', 'authorizationtype': 'graph', 'latency_ms': 90}
        return {'id': aid, 'email': account['email'], 'verify_status': 'oauth_failed', 'verify_imap_status': 'not_run',
                'error': 'AADSTS70000: invalid_grant', 'error_category': 'permanent', 'rotated_refresh_token': '',
                'authorizationtype': 'graph', 'latency_ms': 80}

    task_id = 'test-recheck-pass2'
    stop_ev = threading.Event()
    with app_mod.verify_tasks_lock:
        app_mod.verify_tasks[task_id] = {
            'task_id': task_id, 'status': 'queued', 'total': 2, 'completed': 0,
            'network_error_count': 0, 'results': [], 'probe_imap': True,
            'stop_event': stop_ev, 'stop_requested': False, 'created_at': 1e12, 'updated_at': 1e12,
        }
    with patch.object(app_mod, 'VERIFY_NETWORK_RECHECK_COOLDOWN_SECONDS', 0.0), \
            patch.object(app_mod, 'verify_one_account', side_effect=fake_verify):
        app_mod.run_verify_task(task_id, [a_net['id'], a_perm['id']], probe_imap=True)
    with app_mod.verify_tasks_lock:
        task = dict(app_mod.verify_tasks[task_id])
    assert task['status'] == 'completed' and attempts[a_net['id']] == 2 and attempts[a_perm['id']] == 1
    assert task['recheck_recovered_count'] == 1 and task['network_error_count'] == 0
    with app_mod.app.app_context():
        row = app_mod.get_db().execute('SELECT verify_status, last_refresh_status FROM accounts WHERE id = ?', (a_net['id'],)).fetchone()
        assert row['verify_status'] == 'graph_ok' and row['last_refresh_status'] == 'success'

    # 5. Stop endpoint sets stop_event cleanly.
    stop_id = 'test-stop-task'
    stop_ev2 = threading.Event()
    with app_mod.verify_tasks_lock:
        app_mod.verify_tasks[stop_id] = {
            'task_id': stop_id, 'status': 'running', 'total': 5, 'completed': 1,
            'network_error_count': 0, 'results': [], 'stop_event': stop_ev2,
            'stop_requested': False, 'created_at': 1e12, 'updated_at': 1e12,
        }
    assert client.post(f'/api/accounts/verify-selected/{stop_id}/stop').get_json()['success'] is True
    assert stop_ev2.is_set() is True
