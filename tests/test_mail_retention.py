"""Normal mail local retention cache toggle, upsert, local list/detail/filter, mark-read/delete sync, and retain-bodies API."""

import json
import time
from unittest.mock import patch


def _enable_retention(app_mod, enabled=True):
    with app_mod.app.app_context():
        app_mod.clear_normal_mail_local_retention_enabled_cache()
        app_mod.set_setting('normal_mail_local_retention_enabled', 'true' if enabled else 'false')


def _seed_retained_row(app_mod, account_id, msg_id, *, folder='inbox', id_mode='graph', subject='Cached subject',
                       sender='sender@example.com', received_at='2026-05-27T07:00:00Z', is_read=0,
                       has_attachments=0, body=None, attachments=None):
    with app_mod.app.app_context():
        db = app_mod.get_db()
        db.execute(
            '''
            INSERT INTO retained_normal_mail_messages (
                account_id, folder, provider_message_id, id_mode,
                subject, sender, recipients, received_at, is_read,
                has_attachments, body_preview, body, body_type,
                attachments_json, list_cached, body_cached, body_cached_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'reader@example.com', ?, ?, ?, 'preview', ?, 'html', ?, 1, ?,
                    CASE WHEN ? = 1 THEN CURRENT_TIMESTAMP ELSE NULL END)
            ''',
            (
                account_id, folder, msg_id, id_mode, subject, sender, received_at, is_read,
                has_attachments, body, json.dumps(attachments or []), 1 if body is not None else 0,
                1 if body is not None else 0,
            ),
        )
        db.commit()


def test_retention_switch_cache_status_and_clear_lifecycle(app_mod, client, seed_account):
    acc = seed_account('retained@example.com')

    # Default fresh DB setting is disabled.
    assert client.get('/api/settings').get_json()['settings']['normal_mail_local_retention_enabled'] == 'false'

    # Process cache caches DB setting until cleared or updated via settings API.
    _enable_retention(app_mod, True)
    with app_mod.app.app_context():
        assert app_mod.is_normal_mail_local_retention_enabled() is True
        db = app_mod.get_db()
        db.execute("UPDATE settings SET value = 'false' WHERE key = 'normal_mail_local_retention_enabled'")
        db.commit()
        assert app_mod.is_normal_mail_local_retention_enabled() is True  # still cached
        app_mod.clear_normal_mail_local_retention_enabled_cache()
        assert app_mod.is_normal_mail_local_retention_enabled() is False

    # Updating setting via API refreshes cache AND preserves existing retained rows.
    _enable_retention(app_mod, True)
    _seed_retained_row(app_mod, acc['id'], 'm-with-body', body='<p>body</p>')
    _seed_retained_row(app_mod, acc['id'], 'm-no-body', body=None)

    status = client.get('/api/settings/normal-mail-retention/status').get_json()['status']
    assert status['enabled'] is True and status['saved_message_count'] == 2 and status['cached_body_count'] == 1

    assert client.put('/api/settings', json={'normal_mail_local_retention_enabled': False}).get_json()['success'] is True
    with app_mod.app.app_context():
        assert app_mod.is_normal_mail_local_retention_enabled() is False
        assert app_mod.get_db().execute('SELECT COUNT(*) FROM retained_normal_mail_messages').fetchone()[0] == 2

    # Clear API removes rows asynchronously without disabling switch.
    _enable_retention(app_mod, True)
    cleared = client.post('/api/settings/normal-mail-retention/clear').get_json()
    assert cleared['success'] is True
    deadline = time.time() + 5.0
    while time.time() < deadline:
        st = client.get('/api/settings/normal-mail-retention/status').get_json()['status']
        if st['clear_status']['state'] != 'running':
            break
        time.sleep(0.05)
    with app_mod.app.app_context():
        assert app_mod.is_normal_mail_local_retention_enabled() is True
        assert app_mod.get_db().execute('SELECT COUNT(*) FROM retained_normal_mail_messages').fetchone()[0] == 0


def test_remote_list_upsert_local_query_dedupe_filter_and_sync_actions(app_mod, client, seed_account):
    acc = seed_account('retained@example.com')
    remote = {
        'success': True,
        'emails': [
            {'id': 'g-1', 'id_mode': 'graph', 'subject': 'Graph subject', 'from': 's1@example.com',
             'to': 'a@example.com', 'date': '2026-05-27T04:00:00Z', 'is_read': False,
             'has_attachments': False, 'body_preview': 'Graph preview', 'folder': 'inbox'},
            {'id': 'g-2', 'id_mode': 'graph', 'subject': 'Second subject', 'from': 's2@example.com',
             'to': 'a@example.com', 'date': '2026-05-26T04:00:00Z', 'is_read': True,
             'has_attachments': False, 'body_preview': 'Second preview', 'folder': 'inbox'},
        ],
        'method': 'Graph API',
        'has_more': False,
    }

    # Disabled retention does not persist remote list rows.
    _enable_retention(app_mod, False)
    with patch.object(app_mod, 'fetch_account_emails', return_value=remote):
        r_off = client.get('/api/emails/retained@example.com?folder=inbox').get_json()
    assert r_off['success'] is True and len(r_off['emails']) == 2
    with app_mod.app.app_context():
        assert app_mod.get_db().execute('SELECT COUNT(*) FROM retained_normal_mail_messages').fetchone()[0] == 0

    # Enabled retention persists rows and reports new remote count before upsert.
    _enable_retention(app_mod, True)
    with patch.object(app_mod, 'fetch_account_emails', return_value=remote):
        r_on = client.get('/api/emails/retained@example.com?folder=inbox').get_json()
    assert r_on['success'] is True and r_on.get('new_remote_count', 2) == 2

    # Local list serves persisted rows with keyword filtering (including cached body) and no remote fetch.
    _seed_retained_row(app_mod, acc['id'], 'g-body-hit', subject='Unrelated', body='<p>secret-keyword-xyz</p>')
    with patch.object(app_mod, 'fetch_account_emails', side_effect=AssertionError('should not fetch remotely')):
        local = client.get('/api/emails/retained@example.com?folder=inbox&source=local&keyword=secret-keyword-xyz').get_json()
    assert local['success'] is True and [e['id'] for e in local['emails']] == ['g-body-hit']

    # Mark-read updates retained row only on remote success.
    with patch.object(app_mod, 'mark_emails_read_graph_result', return_value={'success': False, 'success_count': 0, 'failed_count': 1, 'updated_ids': [], 'errors': ['boom']}):
        fail_mr = client.post('/api/emails/mark-read', json={'email': 'retained@example.com', 'method': 'graph', 'folder': 'inbox', 'items': [{'id': 'g-1', 'folder': 'inbox', 'id_mode': 'graph'}]}).get_json()
    assert fail_mr['success'] is False
    with app_mod.app.app_context():
        assert app_mod.get_db().execute("SELECT is_read FROM retained_normal_mail_messages WHERE provider_message_id = 'g-1'").fetchone()['is_read'] == 0

    with patch.object(app_mod, 'mark_emails_read_graph_result', return_value={'success': True, 'success_count': 1, 'failed_count': 0, 'updated_ids': ['g-1'], 'errors': []}):
        ok_mr = client.post('/api/emails/mark-read', json={'email': 'retained@example.com', 'method': 'graph', 'folder': 'inbox', 'items': [{'id': 'g-1', 'folder': 'inbox', 'id_mode': 'graph'}]}).get_json()
    assert ok_mr['success'] is True
    with app_mod.app.app_context():
        assert app_mod.get_db().execute("SELECT is_read FROM retained_normal_mail_messages WHERE provider_message_id = 'g-1'").fetchone()['is_read'] == 1

    # Delete removes retained row only on remote success; malformed JSON handled gracefully without 500.
    for raw_body, ctype in (('', 'text/plain'), ('null', 'application/json'), ('[]', 'application/json')):
        bad = client.post('/api/emails/delete', data=raw_body, content_type=ctype)
        assert bad.status_code == 200 and bad.get_json()['success'] is False

    with patch.object(app_mod, 'delete_emails_graph', return_value={'success': True, 'success_count': 1, 'failed_count': 0, 'errors': []}):
        del_ok = client.post('/api/emails/delete', json={'email': 'retained@example.com', 'ids': ['g-1']}).get_json()
    assert del_ok['success'] is True
    with app_mod.app.app_context():
        assert app_mod.get_db().execute("SELECT 1 FROM retained_normal_mail_messages WHERE provider_message_id = 'g-1'").fetchone() is None


def test_prefer_local_detail_and_retain_bodies_api(app_mod, client, seed_account):
    acc = seed_account('retained@example.com')
    _enable_retention(app_mod, True)
    att_meta = [{'id': 'att-1', 'name': 'doc.pdf', 'content_type': 'application/pdf', 'size': 42, 'is_inline': False}]
    _seed_retained_row(app_mod, acc['id'], 'cached-ok', body='<p>Cached body</p>', has_attachments=1, attachments=att_meta)
    _seed_retained_row(app_mod, acc['id'], 'missing-att', body='<p>Cached body</p>', has_attachments=1, attachments=[])

    # Complete cached row serves directly from local retention without remote calls.
    with patch.object(app_mod, 'get_email_detail_graph_result', side_effect=AssertionError('no remote')):
        hit = client.get('/api/email/retained@example.com/cached-ok?prefer_local=1&folder=inbox&id_mode=graph').get_json()
    assert hit['success'] is True and hit['source'] == 'local_retention' and hit['email']['attachments'] == att_meta

    # Cached row missing attachment metadata falls back to remote and backfills cache.
    graph_detail = {
        'id': 'missing-att', 'subject': 'Filled',
        'from': {'emailAddress': {'address': 's@example.com'}},
        'toRecipients': [{'emailAddress': {'address': 'r@example.com'}}],
        'ccRecipients': [], 'receivedDateTime': '2026-05-27T05:00:00Z',
        'hasAttachments': True, 'body': {'contentType': 'html', 'content': '<p>Fresh</p>'},
    }
    with patch.object(app_mod, 'get_email_detail_graph_result', return_value={'success': True, 'detail': graph_detail}) as d_m, \
            patch.object(app_mod, 'get_email_attachments_graph', return_value=att_meta) as a_m:
        filled = client.get('/api/email/retained@example.com/missing-att?prefer_local=1&method=graph&folder=inbox&id_mode=graph').get_json()
    assert filled['success'] is True and filled.get('source') != 'local_retention' and filled['email']['attachments'] == att_meta
    d_m.assert_called_once() and a_m.assert_called_once()

    # /api/emails/retain-bodies rejects when disabled, persists uncached bodies when enabled.
    items = [{'id': 'rb-1', 'folder': 'inbox', 'id_mode': 'graph', 'method': 'graph'}]
    with app_mod.app.app_context():
        app_mod.upsert_retained_normal_mail_list_items(acc, 'inbox', items)

    _enable_retention(app_mod, False)
    rej = client.post('/api/emails/retain-bodies', json={'email': 'retained@example.com', 'folder': 'inbox', 'items': items}).get_json()
    assert rej['success'] is False and '本地保留未启用' in rej['error']

    _enable_retention(app_mod, True)
    with patch.object(app_mod, 'get_email_detail_graph_result', return_value={'success': True, 'detail': {**graph_detail, 'id': 'rb-1', 'hasAttachments': False}}):
        ok_rb = client.post('/api/emails/retain-bodies', json={'email': 'retained@example.com', 'folder': 'inbox', 'items': items}).get_json()
    assert ok_rb['success'] is True and ok_rb['cached_count'] == 1
    with app_mod.app.app_context():
        row = app_mod.get_db().execute("SELECT body_cached, body FROM retained_normal_mail_messages WHERE provider_message_id = 'rb-1'").fetchone()
        assert row['body_cached'] == 1 and row['body'] == '<p>Fresh</p>'
