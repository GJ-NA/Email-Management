"""Hierarchical groups, account CRUD/import/search/sorting/pinning, projects, and export verification."""

import pytest


# ---------------------------------------------------------------------------
# Hierarchical groups (up to 3 levels)
# ---------------------------------------------------------------------------

def test_three_level_groups_inheritance_counts_and_tree_delete(app_mod, seed_group, seed_account):
    with app_mod.app.app_context():
        db = app_mod.get_db()
        cols = {row[1] for row in db.execute('PRAGMA table_info(groups)').fetchall()}
        indexes = {row[1] for row in db.execute('PRAGMA index_list(groups)').fetchall()}
        assert {'parent_id', 'level'}.issubset(cols)
        assert 'idx_groups_parent_id' in indexes

    root_id = seed_group('客户A', proxy_url='http://root-proxy:8080')
    second_id = seed_group('项目1', parent_id=root_id)
    third_id = seed_group('子类1', parent_id=second_id)

    with app_mod.app.app_context():
        assert app_mod.add_group('超过三级', parent_id=third_id) is None
        assert app_mod.get_group_by_id(root_id)['level'] == 1
        assert app_mod.get_group_by_id(second_id)['level'] == 2
        assert app_mod.get_group_by_id(third_id)['level'] == 3

    seed_account('root@example.com', group_id=root_id)
    seed_account('second@example.com', group_id=second_id)
    seed_account('third@example.com', group_id=third_id)

    with app_mod.app.app_context():
        assert app_mod.get_descendant_group_ids(root_id) == [root_id, second_id, third_id]
        assert app_mod.count_accounts(root_id) == 3
        assert app_mod.get_group_account_count(root_id, recursive=True) == 3
        assert [a['email'] for a in app_mod.load_accounts(root_id, sort_by='email', sort_order='asc')] == [
            'root@example.com', 'second@example.com', 'third@example.com',
        ]
        assert [a['email'] for a in app_mod.search_account_records('example.com', group_id=second_id, sort_by='email', sort_order='asc')] == [
            'second@example.com', 'third@example.com',
        ]
        third_acc = app_mod.get_account_by_email('third@example.com')
        assert app_mod.get_account_proxy_url(third_acc) == 'http://root-proxy:8080'

        deleted = app_mod.delete_group_tree(root_id)
        assert deleted['success'] is True
        assert deleted['deleted_child_count'] == 2
        assert app_mod.get_group_by_id(second_id) is None
        assert app_mod.get_account_by_email('third@example.com')['group_id'] == 1


def test_system_and_default_group_protections(app_mod, client, seed_group):
    with app_mod.app.app_context():
        temp_group = next(g for g in app_mod.load_groups() if g['name'] == '临时邮箱')

    blocked = client.post('/api/groups', json={'name': '临时邮箱子组', 'parent_id': temp_group['id']}).get_json()
    assert blocked['success'] is False
    assert '临时邮箱' in blocked['error']

    # Editing default group with parent_id=None succeeds; moving it under another group fails.
    edit_ok = client.put('/api/groups/1', json={
        'name': '默认分组',
        'description': 'API 编辑描述',
        'color': '#666666',
        'proxy_url': 'socks5h://host:1080',
        'parent_id': None,
    }).get_json()
    assert edit_ok['success'] is True

    parent_id = seed_group('默认保护父级')
    with app_mod.app.app_context():
        ok, err = app_mod.validate_group_move(1, parent_id)
        assert ok is False and err == '默认分组不可移动'
        assert app_mod.update_group(1, '默认分组', '', '#1a1a1a', parent_id=parent_id) is False
        db = app_mod.get_db()
        db.execute('UPDATE groups SET parent_id = ?, level = 2 WHERE id = 1', (parent_id,))
        db.commit()
        res = app_mod.delete_group_tree(parent_id)
        assert res['success'] is False
        assert '默认分组' in res['error']


def test_group_api_persists_proxy_failover_fields(client):
    created = client.post('/api/groups', json={
        'name': '代理分组',
        'proxy_url': 'http://127.0.0.1:7890',
        'fallback_proxy_url_1': 'socks5://127.0.0.1:2080',
        'fallback_proxy_url_2': '直连',
    }).get_json()
    assert created['success'] is True
    gid = created['group_id']

    groups = client.get('/api/groups').get_json()['groups']
    grp = next(g for g in groups if g['id'] == gid)
    assert grp['proxy_url'] == 'http://127.0.0.1:7890'
    assert grp['fallback_proxy_url_1'] == 'socks5://127.0.0.1:2080'
    assert grp['fallback_proxy_url_2'] == '直连'


# ---------------------------------------------------------------------------
# Account import parsing, CRUD, search, tags, and pinning
# ---------------------------------------------------------------------------

def test_account_import_parsing_outlook_163_and_2925(app_mod):
    assert app_mod.get_provider_meta('custom', 'user@2925.com')['key'] == '2925'
    assert app_mod.get_provider_meta('custom', 'user@2925.com')['imap_host'] == 'imap.2925.com'

    # Outlook auto-detects both standard and reversed client_id/refresh_token order.
    for line in (
        'user@outlook.com----pass123----24d9a0ed-8787-4584-883c-2fd79308940a----0.AXEA_refresh',
        'user@outlook.com----pass123----0.AXEA_refresh----24d9a0ed-8787-4584-883c-2fd79308940a',
    ):
        parsed = app_mod.parse_outlook_account_string(line, 'client_id_refresh_token')
        assert parsed['client_id'] == '24d9a0ed-8787-4584-883c-2fd79308940a'
        assert parsed['refresh_token'] == '0.AXEA_refresh'

    # 163 3-field uses POP3 auth code; 2-field stays IMAP for runtime fallback detection.
    three = app_mod.parse_account_import('u@163.com----login-pwd----auth-code', provider='163', account_type='imap')
    assert (three['account_type'], three['imap_host'], three['imap_port'], three['imap_password']) == (
        'pop3', 'pop.163.com', 995, 'auth-code',
    )
    two = app_mod.parse_account_import('u@163.com----auth-code', provider='163', account_type='imap')
    assert (two['account_type'], two['imap_host'], two['imap_port'], two['imap_password']) == (
        'imap', 'imap.163.com', 993, 'auth-code',
    )

    assert app_mod.build_email_query_candidates('User+Team+Code@Gmail.com') == [
        'user+team+code@gmail.com', 'user+team@gmail.com', 'user@gmail.com',
        'user+team+code@googlemail.com', 'user+team@googlemail.com', 'user@googlemail.com',
    ]
    assert app_mod.build_email_query_candidates('alias+team@example.com') == [
        'alias+team@example.com', 'alias@example.com',
    ]


def test_account_crud_preserves_omitted_passwords_and_audits_detail(app_mod, client, anon_client, seed_account):
    acc = seed_account('crud@outlook.com', password='secret-login-pw')
    imap_acc = seed_account(
        'imap@163.com',
        account_type='imap',
        provider='163',
        imap_host='imap.163.com',
        imap_password='secret-imap-pw',
        client_id='',
        refresh_token='',
    )

    assert anon_client.put(f"/api/accounts/{acc['id']}", json={'remark': 'x'}).status_code == 401
    assert client.get(f"/api/accounts/{acc['id']}/secrets").status_code == 404

    detail = client.get(f"/api/accounts/{acc['id']}").get_json()
    assert detail['success'] is True
    assert detail['account']['password'] == 'secret-login-pw'

    with app_mod.app.app_context():
        audit_count = app_mod.get_db().execute(
            "SELECT COUNT(*) FROM audit_logs WHERE resource_type = 'account' AND resource_id = ?",
            (str(acc['id']),),
        ).fetchone()[0]
        assert audit_count >= 1

    # Omitting password fields during update must preserve stored secrets.
    client.put(f"/api/accounts/{acc['id']}", json={
        'email': 'crud@outlook.com', 'client_id': 'client-id', 'refresh_token': 'refresh-token',
        'group_id': 1, 'remark': 'updated', 'status': 'active', 'account_type': 'outlook', 'provider': 'outlook',
    })
    client.put(f"/api/accounts/{imap_acc['id']}", json={
        'email': 'imap@163.com', 'group_id': 1, 'remark': 'updated-imap', 'status': 'active',
        'account_type': 'imap', 'provider': '163', 'imap_host': 'imap.163.com', 'imap_port': 993,
    })
    with app_mod.app.app_context():
        assert app_mod.get_account_by_id(acc['id'])['password'] == 'secret-login-pw'
        assert app_mod.get_account_by_id(imap_acc['id'])['imap_password'] == 'secret-imap-pw'


def test_account_search_bulk_import_tags_and_pinning(app_mod, client, seed_group, seed_account):
    gid = seed_group('搜索分组')
    # Bulk import with shared metadata + pagination check.
    lines = [f'bulk{i:02d}@gmail.com----app-pass-{i}' for i in range(15)]
    imp = client.post('/api/accounts', json={
        'account_string': '\n'.join(lines),
        'group_id': gid,
        'provider': 'gmail',
        'account_type': 'imap',
        'remark': 'shared-note',
    }).get_json()
    assert imp['success'] is True

    paged = client.get(f'/api/accounts?group_id={gid}&limit=10&offset=10').get_json()
    assert paged['total'] == 15 and len(paged['accounts']) == 5

    # Search by whitespace-separated emails and reject >200 keywords.
    search_ok = client.get(f'/api/accounts/search?q=bulk00@gmail.com bulk05@gmail.com&group_id={gid}').get_json()
    assert {a['email'] for a in search_ok['accounts']} == {'bulk00@gmail.com', 'bulk05@gmail.com'}
    too_many = ' '.join(f'k{i}@example.com' for i in range(201))
    assert client.get(f'/api/accounts/search?q={too_many}').get_json()['success'] is False

    # Tagging sets sort_order=1 for untagged accounts while preserving manual sort_order>=2; pin/unpin respects tags.
    a1 = seed_account('pin1@outlook.com', sort_order=0)
    a2 = seed_account('pin2@outlook.com', sort_order=5)
    with app_mod.app.app_context():
        tag_id = app_mod.add_tag('重要', '#0078d4')
    assert client.post('/api/accounts/tags', json={'account_ids': [a1['id'], a2['id']], 'tag_id': tag_id, 'action': 'add'}).get_json()['success'] is True
    with app_mod.app.app_context():
        assert app_mod.get_account_by_id(a1['id'])['sort_order'] == 1
        assert app_mod.get_account_by_id(a2['id'])['sort_order'] == 5

    pinned = client.post(f"/api/accounts/{a1['id']}/pin", json={'pinned': True}).get_json()
    assert pinned['success'] is True and pinned['pinned'] is True and pinned['sort_order'] >= 2
    unpinned = client.post(f"/api/accounts/{a1['id']}/pin", json={'pinned': False}).get_json()
    assert unpinned['success'] is True and unpinned['sort_order'] == 1  # retains tag boost

    assert client.post('/api/accounts/batch-pin', json={'account_ids': [a1['id'], a2['id']], 'pinned': True}).get_json()['updated_count'] == 2
    assert client.post('/api/accounts/tags', json={'account_ids': [a1['id'], a2['id']], 'tag_id': tag_id, 'action': 'remove'}).get_json()['success'] is True
    assert client.post('/api/accounts/batch-pin', json={'account_ids': [a1['id']], 'pinned': False}).get_json()['success'] is True
    with app_mod.app.app_context():
        assert app_mod.get_account_by_id(a1['id'])['sort_order'] == 0


# ---------------------------------------------------------------------------
# Project claiming & group-scoped replenishment
# ---------------------------------------------------------------------------

def test_project_lifecycle_group_scope_and_manual_failed_reset(client, seed_group, seed_account):
    root_id = seed_group('项目父组')
    child_id = seed_group('项目子组', parent_id=root_id)
    other_id = seed_group('项目外组')
    a_root = seed_account('p-root@example.com', group_id=root_id)
    seed_account('p-child@example.com', group_id=child_id)
    seed_account('p-other@example.com', group_id=other_id)

    started = client.post('/api/projects/start', json={
        'project_key': 'hier', 'name': '层级项目', 'group_ids': [root_id],
    }).get_json()
    assert started['success'] is True
    assert started['data']['added_count'] == 2

    # Adding a new account to child group replenishes on restart; other group stays excluded.
    seed_account('p-child-2@example.com', group_id=child_id)
    seed_account('p-other-2@example.com', group_id=other_id)
    replenished = client.post('/api/projects/start', json={'project_key': 'hier'}).get_json()
    assert replenished['data']['created'] is False
    assert replenished['data']['added_count'] == 1
    assert replenished['data']['total_count'] == 3

    # Failed claim cannot be reclaimed until reset-failed is called.
    single_id = seed_group('单账号组')
    acc = seed_account('retry@example.com', group_id=single_id)
    client.post('/api/projects/start', json={'project_key': 'solo', 'name': 'Solo', 'group_ids': [single_id]})
    claim = client.post('/api/projects/solo/claim-random', json={'caller_id': 'w1', 'task_id': 't1'}).get_json()
    assert claim['success'] is True
    assert client.post('/api/projects/solo/complete-failed', json={
        'account_id': acc['id'], 'claim_token': claim['data']['claim_token'],
        'caller_id': 'w1', 'task_id': 't1', 'detail': 'blocked',
    }).get_json()['success'] is True
    assert client.post('/api/projects/solo/claim-random', json={'caller_id': 'w2', 'task_id': 't2'}).get_json()['success'] is False
    assert client.post('/api/projects/solo/reset-failed', json={'account_id': acc['id'], 'detail': 'retry'}).get_json()['success'] is True
    reclaim = client.post('/api/projects/solo/claim-random', json={'caller_id': 'w3', 'task_id': 't3'}).get_json()
    assert reclaim['success'] is True and reclaim['data']['account_id'] == acc['id']
    assert a_root['id'] > 0


# ---------------------------------------------------------------------------
# Export deduplication & secondary password verification
# ---------------------------------------------------------------------------

def test_recursive_group_export_dedupes_and_secondary_verification_binds_session(app_mod, client, login_client, seed_group, seed_account):
    root_id = seed_group('导出父组')
    child_id = seed_group('导出子组', parent_id=root_id)
    a1 = seed_account('exp-root@example.com', group_id=root_id)
    a2 = seed_account('exp-child@example.com', group_id=child_id)

    with app_mod.app.app_context():
        app_mod.set_setting('login_password', app_mod.hash_password('export-sec-pass'))
        single = app_mod.build_group_export_content([root_id])
        overlap = app_mod.build_group_export_content([root_id, child_id])
        all_groups = app_mod.build_all_groups_export_content()
    assert single['total_count'] == 2
    assert overlap['total_count'] == 2
    assert overlap['content'].count('exp-child@example.com') == 1
    assert all_groups['total_count'] == 2

    # Rate limit on /api/export/verify.
    for _ in range(app_mod.MAX_LOGIN_ATTEMPTS):
        r = client.post('/api/export/verify', json={'password': 'wrong'})
        assert r.status_code == 200 and r.get_json()['success'] is False
    assert client.post('/api/export/verify', json={'password': 'export-sec-pass'}).status_code == 429

    app_mod.login_attempts.clear()
    verify = client.post('/api/export/verify', json={'password': 'export-sec-pass'}).get_json()
    assert verify['success'] is True
    token = verify['verify_token']

    # Another logged-in session cannot replay the verify_token (and invalid attempt consumes it).
    other = login_client(app_mod.app.test_client())
    assert other.post('/api/accounts/export', json={'verify_token': token, 'group_ids': [root_id]}).status_code == 401

    # Fresh token on original session exports selected accounts once, then is consumed.
    token2 = client.post('/api/export/verify', json={'password': 'export-sec-pass'}).get_json()['verify_token']
    ok_export = client.post('/api/accounts/export-selected', json={
        'verify_token': token2, 'account_ids': [a1['id'], a2['id']],
    })
    assert ok_export.status_code == 200
    assert 'exp-root@example.com' in ok_export.get_data(as_text=True)
    replay = client.post('/api/accounts/export-selected', json={
        'verify_token': token2, 'account_ids': [a1['id']],
    })
    assert replay.status_code == 401
