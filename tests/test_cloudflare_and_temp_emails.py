"""Cloudflare multi-channel management, migration, global mail, batch/AI generation, import/export, and temp email tags."""

from unittest.mock import patch


class _FakeAIResp:
    def __init__(self, status_code=200, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text

    def json(self):
        return self._payload


# ---------------------------------------------------------------------------
# Legacy migration & multi-channel CRUD
# ---------------------------------------------------------------------------

def test_legacy_cloudflare_settings_migration_is_encrypted_and_idempotent(app_mod):
    with app_mod.app.app_context():
        # Empty legacy settings must not create a blank default channel.
        app_mod.init_db()
        assert app_mod.list_cloudflare_channels(include_disabled=True) == []

        # Populate legacy settings + existing temp email and run init_db migration.
        app_mod.set_setting('cloudflare_worker_domain', 'legacy.example.workers.dev')
        app_mod.set_setting('cloudflare_email_domains', 'legacy.example.com, alt.example.com')
        app_mod.set_setting('cloudflare_admin_password', 'legacy-admin-pw')
        assert app_mod.add_temp_email('legacy@legacy.example.com', provider='cloudflare', cloudflare_address_id='addr-1')
        app_mod.init_db()

        channels = app_mod.list_cloudflare_channels(include_disabled=True)
        assert len(channels) == 1
        ch = channels[0]
        assert ch['is_default'] is True and ch['email_domains'] == ['legacy.example.com', 'alt.example.com']
        db = app_mod.get_db()
        raw_pw = db.execute('SELECT admin_password FROM cloudflare_channels WHERE id = ?', (ch['id'],)).fetchone()['admin_password']
        assert raw_pw != 'legacy-admin-pw' and app_mod.decrypt_data(raw_pw) == 'legacy-admin-pw'
        assert app_mod.get_temp_email_by_address('legacy@legacy.example.com')['cloudflare_channel_id'] == ch['id']

        # Re-running init_db is idempotent and deduplicates legacy case-conflicting names.
        app_mod.init_db()
        assert db.execute('SELECT COUNT(*) FROM cloudflare_channels').fetchone()[0] == 1

        db.execute('DROP INDEX IF EXISTS idx_cloudflare_channels_name_lower')
        db.execute(
            'INSERT INTO cloudflare_channels (name, worker_domain, admin_password, enabled, is_default) VALUES (?, ?, ?, 1, 0)',
            (ch['name'].swapcase(), 'dup.example.workers.dev', app_mod.encrypt_data('pw')),
        )
        db.commit()
        app_mod.init_db()
        names = [c['name'].lower() for c in app_mod.list_cloudflare_channels(include_disabled=True)]
        assert len(names) == len(set(names)) == 2


def test_channel_crud_case_insensitive_uniqueness_delete_protection_and_test(app_mod, client):
    # Optional email_domains + case-insensitive unique name + secret not echoed back.
    c1 = client.post('/api/cloudflare/channels', json={
        'name': 'CfMail', 'worker_domain': 'cfmail.example.workers.dev',
        'admin_password': 'admin-secret', 'is_default': True,
    }).get_json()
    assert c1['success'] is True and c1['channel']['email_domains'] == []
    assert 'admin_password' not in c1['channel'] and c1['channel']['admin_password_configured'] is True
    cid = c1['channel']['id']

    dup = client.post('/api/cloudflare/channels', json={
        'name': 'cfmail', 'worker_domain': 'other.example.workers.dev', 'admin_password': 'pw',
    }).get_json()
    assert dup['success'] is False and '名称已存在' in dup['error']

    # Connection test: 404 for unknown, success & partial failure for existing.
    assert client.post('/api/cloudflare/channels/99999/test').status_code == 404
    with patch.object(app_mod, 'cloudflare_get_domains', return_value=(['a.com'], None)), \
            patch.object(app_mod, 'cloudflare_get_admin_addresses', return_value={'success': True, 'addresses': [], 'count': 0}), \
            patch.object(app_mod, 'cloudflare_get_admin_messages', return_value={'success': True, 'messages': [], 'count': 0}):
        ok_test = client.post(f'/api/cloudflare/channels/{cid}/test').get_json()
    assert ok_test['success'] is True and len(ok_test['tests']) == 3

    with patch.object(app_mod, 'cloudflare_get_domains', return_value=([], 'err')), \
            patch.object(app_mod, 'cloudflare_get_admin_addresses', return_value={'success': False, 'error': 'auth'}), \
            patch.object(app_mod, 'cloudflare_get_admin_messages', return_value={'success': True, 'messages': [], 'count': 0}):
        partial = client.post(f'/api/cloudflare/channels/{cid}/test').get_json()
    assert partial['success'] is False and sum(not t['success'] for t in partial['tests']) == 2

    # Disabling blocks domains query; bound temp email blocks deletion.
    assert client.put(f'/api/cloudflare/channels/{cid}', json={'name': 'cfmail', 'worker_domain': 'cfmail.example.workers.dev', 'enabled': False}).get_json()['success'] is True
    assert '不可用' in client.get(f'/api/cloudflare/domains?channel_id={cid}').get_json()['error']
    with app_mod.app.app_context():
        app_mod.add_temp_email('bound@example.com', provider='cloudflare', cloudflare_address_id='a1', cloudflare_channel_id=cid)
    del_resp = client.delete(f'/api/cloudflare/channels/{cid}').get_json()
    assert del_resp['success'] is False and '引用' in del_resp['error']


# ---------------------------------------------------------------------------
# Global messages & batch generation
# ---------------------------------------------------------------------------

def test_cloudflare_global_messages_scoping_and_gmail_fallback(app_mod, client, seed_cf_channel):
    default_id = seed_cf_channel('cf-default', is_default=True)
    other_id = seed_cf_channel('cf-other')
    disabled_id = seed_cf_channel('cf-disabled', enabled=False)

    assert client.get('/api/cloudflare/messages?channel_id=99999').status_code == 404
    assert client.get(f'/api/cloudflare/messages?channel_id={disabled_id}').status_code == 400

    # Missing channel_id uses default channel.
    with patch.object(app_mod, 'cloudflare_get_admin_messages', return_value={'success': True, 'messages': [], 'count': 0}) as m:
        res = client.get('/api/cloudflare/messages?limit=20&offset=0').get_json()
    assert res['success'] is True and res['channel_id'] == default_id
    assert m.call_args.kwargs['channel']['id'] == default_id

    # Selected channel retries googlemail fallback without touching other channel or temp_emails table.
    raw = 'From: s@example.com\r\nTo: user@googlemail.com\r\nSubject: Code\r\n\r\n654321'
    with patch.object(app_mod, 'cloudflare_get_admin_messages', side_effect=[
        {'success': True, 'messages': [], 'count': 0},
        {'success': True, 'messages': [{'id': 1, 'address': 'user@googlemail.com', 'raw': raw}], 'count': 1},
    ]) as m2:
        res2 = client.get(f'/api/cloudflare/messages?channel_id={other_id}&address=user@gmail.com').get_json()
    assert res2['success'] is True and res2['fallback_used'] is True and res2['queried_email'] == 'user@googlemail.com'
    assert all(c.kwargs['channel']['id'] == other_id for c in m2.call_args_list)
    with app_mod.app.app_context():
        assert app_mod.get_db().execute('SELECT COUNT(*) FROM temp_emails').fetchone()[0] == 0


def test_cloudflare_batch_generate_explicit_usernames_tags_and_validation(app_mod, client, seed_cf_channel):
    cid = seed_cf_channel('cf-gen', is_default=True)
    disabled_id = seed_cf_channel('cf-off', enabled=False)
    with app_mod.app.app_context():
        tag_id = app_mod.add_tag('批量标签', '#3366ff')

    assert client.post('/api/temp-emails/generate-batch', json={'provider': 'cloudflare', 'channel_id': cid, 'domain': 'cf-gen.example.com', 'count': 0}).get_json()['success'] is False
    assert client.post('/api/temp-emails/generate-batch', json={'provider': 'cloudflare', 'channel_id': disabled_id, 'domain': 'cf-off.example.com', 'count': 1}).get_json()['success'] is False

    # Rejects invalid explicit username lists before calling Cloudflare API.
    for overrides, expected_err in (
        ({'count': 2, 'usernames': ['alpha']}, '数量'),
        ({'count': 2, 'usernames': ['dupe', 'du.pe']}, '重复'),
        ({'count': 1, 'usernames': ['!!']}, '格式'),
    ):
        with patch.object(app_mod, 'cloudflare_create_address') as create_m:
            r = client.post('/api/temp-emails/generate-batch', json={'provider': 'cloudflare', 'channel_id': cid, 'domain': 'cf-gen.example.com', **overrides}).get_json()
        assert r['success'] is False and expected_err in r['error']
        create_m.assert_not_called()

    # Partial failure with explicit usernames + tag binding (unknown tags ignored).
    results = [
        {'address': 'alpha@cf-gen.example.com', 'jwt': 'jwt-a', 'id': 'id-a'},
        {'success': False, 'error': 'upstream rejected'},
        {'address': 'gamma@cf-gen.example.com', 'id': 'id-g'},
    ]
    with patch.object(app_mod, 'cloudflare_create_address', side_effect=results):
        ok = client.post('/api/temp-emails/generate-batch', json={
            'provider': 'cloudflare', 'channel_id': cid, 'domain': 'cf-gen.example.com',
            'count': 3, 'usernames': ['alpha', 'beta@example.com', 'gamma'], 'tag_ids': [tag_id, 999999, 'bad'],
        }).get_json()
    assert ok['success'] is True and ok['created_count'] == 2 and ok['failed_count'] == 1
    assert ok['failures'][0]['username'] == 'beta'
    with app_mod.app.app_context():
        saved = app_mod.get_temp_email_by_address('alpha@cf-gen.example.com')
        assert [t['id'] for t in app_mod.get_temp_email_tags(saved['id'])] == [tag_id]

    # Empty usernames list uses random generator without implicitly calling AI.
    with patch.object(app_mod, 'request_cloudflare_ai_usernames') as ai_m, \
            patch.object(app_mod, 'generate_random_temp_name', side_effect=['rand1', 'rand2']), \
            patch.object(app_mod, 'cloudflare_create_address', side_effect=lambda username=None, **_kw: {'address': f'{username}@cf-gen.example.com', 'id': username}):
        rand = client.post('/api/temp-emails/generate-batch', json={
            'provider': 'cloudflare', 'channel_id': cid, 'domain': 'cf-gen.example.com', 'count': 2, 'usernames': [],
        }).get_json()
    assert rand['success'] is True and rand['emails'] == ['rand1@cf-gen.example.com', 'rand2@cf-gen.example.com']
    ai_m.assert_not_called()


# ---------------------------------------------------------------------------
# AI username settings, key-leak guard, test & generate endpoints
# ---------------------------------------------------------------------------

def test_cloudflare_ai_username_settings_key_guard_test_and_generate(app_mod, client):
    # Disabled by default.
    assert '未启用' in client.post('/api/cloudflare/ai-usernames/generate', json={'count': 2}).get_json()['error']

    # Save encrypted AI config -> verify masked in GET -> preserve on blank -> clear via flag.
    assert client.put('/api/settings', json={
        'cloudflare_ai_username_enabled': True,
        'cloudflare_ai_username_api_url': 'https://ai.example.com/v1',
        'cloudflare_ai_username_model': 'gpt-test',
        'cloudflare_ai_username_api_key': 'secret-ai-key',
        'cloudflare_ai_username_prompt': 'Generate {count} names with {seed}',
    }).get_json()['success'] is True
    with app_mod.app.app_context():
        assert app_mod.get_setting('cloudflare_ai_username_api_key') != 'secret-ai-key'
        assert app_mod.get_setting_decrypted('cloudflare_ai_username_api_key') == 'secret-ai-key'
    settings = client.get('/api/settings').get_json()['settings']
    assert settings['cloudflare_ai_username_api_key_configured'] is True
    assert settings.get('cloudflare_ai_username_api_key') != 'secret-ai-key'

    # Security guard: /test must NOT forward saved API key to a different api_url.
    captured = {}
    def capture_req(cfg, _cnt):
        captured['key'] = cfg.get('api_key', '')
        return {'success': False, 'error': 'stop'}

    with patch.object(app_mod, 'request_cloudflare_ai_usernames', side_effect=capture_req):
        client.post('/api/cloudflare/ai-usernames/test', json={'api_url': 'https://attacker.example/v1', 'model': 'gpt-test'})
        assert captured['key'] == ''
        client.post('/api/cloudflare/ai-usernames/test', json={'api_url': 'https://ai.example.com/v1', 'model': 'gpt-test'})
        assert captured['key'] == 'secret-ai-key'

    # Generate parses JSON list cleanly and rejects count mismatches without padding/truncating.
    ok_payload = {'choices': [{'message': {'content': '["Alpha.One", "Beta_Two"]'}}]}
    with patch.object(app_mod.requests, 'post', return_value=_FakeAIResp(200, ok_payload)):
        gen = client.post('/api/cloudflare/ai-usernames/generate', json={'count': 2}).get_json()
    assert gen['success'] is True and gen['usernames'] == ['alphaone', 'betatwo']

    for bad_content in ('["onlyone"]', '["a", "b", "c"]', '["dup", "dup"]'):
        with patch.object(app_mod.requests, 'post', return_value=_FakeAIResp(200, {'choices': [{'message': {'content': bad_content}}]})):
            bad = client.post('/api/cloudflare/ai-usernames/generate', json={'count': 2}).get_json()
        assert bad['success'] is False

    # Clear API key flag removes stored secret.
    assert client.put('/api/settings', json={'cloudflare_ai_username_clear_api_key': True}).get_json()['success'] is True
    assert client.get('/api/settings').get_json()['settings']['cloudflare_ai_username_api_key_configured'] is False


# ---------------------------------------------------------------------------
# Import / auto-import / export / temp email tags / removed legacy providers
# ---------------------------------------------------------------------------

def test_cloudflare_import_auto_import_admin_read_export_and_tags(app_mod, client, seed_cf_channel):
    us_id = seed_cf_channel('cfmail-us', is_default=True)
    hk_id = seed_cf_channel('cfmail-hk')
    with app_mod.app.app_context():
        tag1 = app_mod.add_tag('导入标签', '#2563eb')
        tag2 = app_mod.add_tag('待清理', '#ff6600')

    # Multi-channel section import + tag binding + unknown channel error.
    imp = client.post('/api/temp-emails/import', json={
        'provider': 'cloudflare', 'cloudflare_channel_id': us_id, 'tag_ids': [tag1],
        'account_string': '[cloudflare:cfmail-hk]\nhk@hk.example.com\n[cloudflare]\nus@us.example.com',
    }).get_json()
    assert imp['success'] is True
    assert '渠道不存在' in client.post('/api/temp-emails/import', json={
        'provider': 'cloudflare', 'account_string': '[cloudflare:missing]\nx@example.com',
    }).get_json()['error']

    # Temp email list returns tags & strips legacy secret columns; batch tag add/remove works.
    listed = client.get('/api/temp-emails').get_json()
    assert listed['success'] is True
    by_addr = {e['email']: e for e in listed['emails']}
    assert by_addr['us@us.example.com']['tags'][0]['name'] == '导入标签'
    for secret_col in ('duckmail_password', 'duckmail_token', 'cloudflare_jwt'):
        assert secret_col not in by_addr['us@us.example.com']

    us_tid = by_addr['us@us.example.com']['id']
    assert client.post('/api/temp-emails/tags', json={'temp_email_ids': [us_tid], 'tag_id': tag2, 'action': 'add'}).get_json()['success'] is True
    assert client.post('/api/temp-emails/tags', json={'temp_email_ids': [us_tid], 'tag_id': tag1, 'action': 'remove'}).get_json()['success'] is True
    with app_mod.app.app_context():
        assert [t['name'] for t in app_mod.get_temp_email_tags(us_tid)] == ['待清理']

    # Export groups by channel name without JWT suffix.
    with app_mod.app.app_context():
        exported = '\n'.join(app_mod.build_group_export_content([app_mod.get_temp_email_group_id()])['lines'])
    assert '[cloudflare:cfmail-us]' in exported and '[cloudflare:cfmail-hk]' in exported
    assert '----' not in exported

    # Admin API message read works without JWT; streaming auto-import keeps app context; pagination loop is capped.
    raw = 'From: s@example.com\r\nTo: us@us.example.com\r\nSubject: Admin Read\r\n\r\nBody'
    with patch.object(app_mod, 'cloudflare_get_admin_messages', return_value={'success': True, 'messages': [{'id': '1', 'raw': raw}], 'count': 1}):
        msg_resp = client.get('/api/temp-emails/us@us.example.com/messages').get_json()
    assert msg_resp['success'] is True and msg_resp['method'] == 'Cloudflare Admin' and msg_resp['emails'][0]['subject'] == 'Admin Read'

    class FakeAddrResp:
        status_code = 200
        text = ''
        def json(self):
            return {'results': [{'id': 'a-s1', 'name': 'stream@cfmail-us.example.com'}], 'count': 1}

    with patch.object(app_mod.requests, 'get', return_value=FakeAddrResp()):
        stream_body = client.post('/api/temp-emails/import-cloudflare-addresses', json={
            'cloudflare_channel_id': us_id, 'page_size': 10, 'stream': True,
        }, buffered=False).get_data(as_text=True)
    assert '"type": "complete"' in stream_body and '"success": true' in stream_body

    # Fast loop-protection check using page_size=1 (100 rows total instead of 10,000).
    def endless_pages(limit, offset, query='', channel=None):
        return {'success': True, 'addresses': [{'id': f'loop-{offset}', 'name': f'loop{offset}@example.com'}], 'count': 999999}

    with patch.object(app_mod, 'cloudflare_get_admin_addresses', side_effect=endless_pages) as loop_m:
        loop_res = client.post('/api/temp-emails/import-cloudflare-addresses', json={'cloudflare_channel_id': hk_id, 'page_size': 1}).get_json()
    assert loop_res['success'] is True and loop_m.call_count == 100
    assert '已达到最大分页限制' in '；'.join(loop_res.get('errors', []))

    # Removed GPTMail / DuckMail providers return 400 / 404.
    assert client.get('/api/duckmail/domains').status_code == 404
    for legacy_provider in ('gptmail', 'duckmail'):
        assert client.post('/api/temp-emails/generate', json={'provider': legacy_provider}).status_code == 400
        assert client.post('/api/temp-emails/import', json={'provider': legacy_provider, 'account_string': 'a@b.com'}).status_code == 400
