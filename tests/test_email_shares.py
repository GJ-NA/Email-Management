"""Read-only email share link lifecycle, scoping, throttling, and anonymous isolation."""

from datetime import timedelta
from urllib.parse import urlparse
from unittest.mock import patch


def _create_share(client, account_id, **payload):
    body = {'account_id': account_id, 'duration_minutes': 60, **payload}
    resp = client.post('/api/email-shares', json=body)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['success'] is True
    return data['share']


def _token(share):
    return urlparse(share['share_url']).path.rstrip('/').split('/')[-1]


def test_share_crud_strict_parsing_filtering_and_batch_ops(client, seed_account):
    acc1 = seed_account('shared1@example.com')
    acc2 = seed_account('shared2@example.com')

    timed = _create_share(client, acc1['id'], duration_minutes=60)
    assert timed['never_expires'] is False and timed['expires_at']
    assert '/share/email/' in timed['share_url']

    never = _create_share(client, acc1['id'], never_expires=True, duration_minutes=-1)
    assert never['never_expires'] is True and never['expires_at'] is None

    str_false = _create_share(client, acc2['id'], never_expires='false', duration_minutes=30)
    assert str_false['never_expires'] is False and str_false['expires_at']

    # Validation checks.
    assert client.post('/api/email-shares', json={'email': 'missing@example.com', 'duration_minutes': 60}).status_code == 404
    assert client.post('/api/email-shares', json={'account_id': acc1['id'], 'duration_minutes': 0}).status_code == 400
    assert client.post('/api/email-shares', json={'account_id': acc1['id'], 'never_expires': 'maybe', 'duration_minutes': 30}).status_code == 400
    assert client.get('/api/email-shares?account_id=0').status_code == 400
    assert client.get('/api/email-shares?account_id=abc').status_code == 400

    # Account filter + single delete + batch cancel + batch delete.
    filtered = client.get(f"/api/email-shares?account_id={acc1['id']}").get_json()['shares']
    assert len(filtered) == 2 and all(s['account_id'] == acc1['id'] for s in filtered)

    assert client.delete(f"/api/email-shares/{timed['id']}").get_json()['success'] is True
    assert client.post('/api/email-shares/batch-cancel', json={'share_ids': [never['id'], str_false['id']]}).get_json()['success'] is True
    remaining = client.get('/api/email-shares').get_json()['shares']
    assert all(s['status'] == 'revoked' for s in remaining)

    assert client.post('/api/email-shares/batch-delete', json={'share_ids': [never['id'], str_false['id']]}).get_json()['success'] is True
    assert client.get('/api/email-shares').get_json()['shares'] == []


def test_share_statuses_and_revoked_page_hides_account_email(app_mod, client, anon_client, seed_account):
    acc = seed_account('secret-shared@example.com')
    share = _create_share(client, acc['id'])
    tok = _token(share)

    # Cancel is idempotent and revoked share hides email in rendered HTML.
    for _ in range(2):
        cancel = client.post(f"/api/email-shares/{share['id']}/cancel")
        assert cancel.status_code == 200 and cancel.get_json()['share']['status'] == 'revoked'
    revoked_status = anon_client.get(f'/api/share/email/{tok}/status')
    assert revoked_status.status_code == 404 and revoked_status.get_json()['status'] == 'revoked'
    revoked_page = anon_client.get(f'/share/email/{tok}')
    assert revoked_page.status_code == 200
    assert 'secret-shared@example.com' not in revoked_page.get_data(as_text=True)

    # Expired token status.
    expired_token = 'expired-share-token'
    with app_mod.app.app_context():
        db = app_mod.get_db()
        db.execute(
            'INSERT INTO email_share_links (account_id, token_hash, token_encrypted, expires_at, never_expires) '
            "VALUES (?, ?, ?, '2000-01-01 00:00:00', 0)",
            (acc['id'], app_mod.hash_email_share_token(expired_token), app_mod.encrypt_data(expired_token)),
        )
        db.commit()
    expired_resp = anon_client.get(f'/api/share/email/{expired_token}/status')
    assert expired_resp.status_code == 404 and expired_resp.get_json()['status'] == 'expired'

    # Never-expiring active & invalid token statuses.
    never = _create_share(client, acc['id'], never_expires=True, duration_minutes=-1)
    assert anon_client.get(f'/api/share/email/{_token(never)}/status').get_json()['never_expires'] is True
    invalid = anon_client.get('/api/share/email/no-such-token/status')
    assert invalid.status_code == 404 and invalid.get_json()['status'] == 'invalid'


def test_anonymous_share_enforces_account_folder_imap_id_and_read_only(app_mod, client, anon_client, seed_account):
    acc = seed_account('shared@example.com')
    seed_account('other@example.com')
    share = _create_share(client, acc['id'])
    tok = _token(share)

    # Bound strictly to shared account; other account query rejected with 403.
    with patch.object(app_mod, 'fetch_account_emails', return_value={
        'success': True, 'emails': [{'id': 'msg-1', 'subject': 'Shared Mail', 'folder': 'inbox'}],
        'method': 'Graph API', 'has_more': False,
    }) as list_mock:
        ok = anon_client.get(f'/api/share/email/{tok}/emails?folder=inbox')
    assert ok.status_code == 200 and ok.get_json()['emails'][0]['subject'] == 'Shared Mail'
    assert list_mock.call_args.args[0]['email'] == 'shared@example.com'
    assert anon_client.get(f'/api/share/email/{tok}/emails?email=other@example.com').status_code == 403

    # Only inbox & junkemail allowed.
    for folder in ('deleteditems', 'all'):
        assert anon_client.get(f'/api/share/email/{tok}/emails?folder={folder}').status_code == 400
    assert anon_client.get(f'/api/share/email/{tok}/email/msg-1?folder=deleteditems').status_code == 400

    # IMAP injection message ID rejected with 400.
    assert anon_client.get(f'/api/share/email/{tok}/email/1%20BODY[TEXT]?folder=inbox&method=imap').status_code == 400

    # Graph detail passes folder restriction and strips internal details on error.
    with patch.object(app_mod, 'get_email_detail_graph_result', return_value={
        'success': False,
        'error': {'code': 'NOT_FOUND', 'message': '未找到邮件', 'details': 'imap_host=secret.internal'},
    }) as graph_mock:
        detail_err = anon_client.get(f'/api/share/email/{tok}/email/valid-msg-id?folder=inbox&method=graph')
    assert detail_err.status_code == 200
    body = detail_err.get_json()
    assert body['success'] is False and 'details' not in body and 'secret.internal' not in str(body)
    assert graph_mock.call_args.kwargs.get('folder') == 'inbox'

    # Read-only & no management permissions.
    assert anon_client.get('/api/email-shares').status_code == 401
    assert anon_client.post(f'/api/share/email/{tok}/emails').status_code == 405
    assert anon_client.post('/api/emails/delete', json={'email': 'shared@example.com', 'ids': ['msg-1']}).status_code == 401


def test_share_last_accessed_timestamp_is_throttled(app_mod, client, anon_client, seed_account):
    acc = seed_account('throttle@example.com')
    share = _create_share(client, acc['id'])
    tok = _token(share)

    assert anon_client.get(f'/api/share/email/{tok}/status').status_code == 200
    with app_mod.app.app_context():
        db = app_mod.get_db()
        first_ts = db.execute('SELECT last_accessed_at FROM email_share_links WHERE id = ?', (share['id'],)).fetchone()['last_accessed_at']

    assert anon_client.get(f'/api/share/email/{tok}/status').status_code == 200
    with app_mod.app.app_context():
        db = app_mod.get_db()
        assert db.execute('SELECT last_accessed_at FROM email_share_links WHERE id = ?', (share['id'],)).fetchone()['last_accessed_at'] == first_ts
        stale = (app_mod.utc_now_naive() - timedelta(seconds=app_mod.EMAIL_SHARE_ACCESS_TOUCH_MIN_SECONDS + 30)).strftime('%Y-%m-%d %H:%M:%S')
        db.execute('UPDATE email_share_links SET last_accessed_at = ? WHERE id = ?', (stale, share['id']))
        db.commit()

    assert anon_client.get(f'/api/share/email/{tok}/status').status_code == 200
    with app_mod.app.app_context():
        updated_ts = app_mod.get_db().execute('SELECT last_accessed_at FROM email_share_links WHERE id = ?', (share['id'],)).fetchone()['last_accessed_at']
    assert updated_ts != stale
