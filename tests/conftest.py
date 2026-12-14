import atexit
import importlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

import pytest


ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# Isolate tests completely from any local .env and live runtime/ database.
os.environ['EMAIL_MANAGEMENT_SKIP_DOTENV'] = '1'
os.environ.setdefault('SECRET_KEY', 'test-secret-key')
_test_root = ROOT_DIR / '.test_tmp'
_test_root.mkdir(parents=True, exist_ok=True)
_temp_dir = tempfile.mkdtemp(prefix='pytest-', dir=_test_root)
os.environ['DATABASE_PATH'] = os.path.join(_temp_dir, 'test.db')
atexit.register(shutil.rmtree, _temp_dir, ignore_errors=True)

_MUTABLE_TABLES = (
    'project_account_events',
    'project_accounts',
    'project_group_scopes',
    'projects',
    'email_share_links',
    'retained_normal_mail_messages',
    'account_refresh_logs',
    'account_aliases',
    'account_tags',
    'outlook_upload_accounts',
    'forward_logs',
    'forwarding_logs',
    'accounts',
    'temp_email_tags',
    'temp_email_messages',
    'temp_emails',
    'cloudflare_channels',
    'tags',
    'audit_logs',
    'token_refresh_state',
)

_em_module = None
_default_settings_snapshot = None


def pytest_addoption(parser):
    # Kept as a harmless no-op flag for backward compatibility with older scripts.
    parser.addoption(
        '--full',
        action='store_true',
        default=False,
        help='(deprecated no-op) the entire concise test suite now runs by default',
    )


def _get_app_module():
    global _em_module, _default_settings_snapshot
    if _em_module is None:
        _em_module = importlib.import_module('email_management')
        _em_module.app.config['TESTING'] = True
        _em_module.app.config['WTF_CSRF_ENABLED'] = False
        with _em_module.app.app_context():
            _em_module.init_db()
            db = _em_module.get_db()
            _default_settings_snapshot = [
                (row['key'], row['value'])
                for row in db.execute('SELECT key, value FROM settings').fetchall()
            ]
    return _em_module


def _reset_runtime_state(em) -> None:
    em.login_attempts.clear()
    em._sliding_rate_buckets.clear()
    em.export_verify_tokens.clear()
    em.extension_login_tokens.clear()
    em.refresh_stream_tickets.clear()
    with em.verify_tasks_lock:
        em.verify_tasks.clear()
    if hasattr(em, 'clear_mail_runtime_caches'):
        em.clear_mail_runtime_caches()
    if hasattr(em, 'clear_normal_mail_local_retention_enabled_cache'):
        em.clear_normal_mail_local_retention_enabled_cache()
    if hasattr(em, 'set_normal_mail_retention_clear_status'):
        em.set_normal_mail_retention_clear_status('idle', '普通邮箱本地缓存清理空闲')
    if hasattr(em, 'shutdown_scheduler'):
        em.shutdown_scheduler()


def _reset_database(em) -> None:
    with em.app.app_context():
        db = em.get_db()
        for table in _MUTABLE_TABLES:
            db.execute(f'DELETE FROM {table}')
        db.execute('UPDATE groups SET parent_id = NULL, level = 1')
        db.execute("DELETE FROM groups WHERE name NOT IN ('默认分组', '临时邮箱')")
        db.execute(
            "UPDATE groups SET parent_id = NULL, level = 1, description = '', color = '#1a1a1a', "
            "proxy_url = '', fallback_proxy_url_1 = '', fallback_proxy_url_2 = '' "
            "WHERE name IN ('默认分组', '临时邮箱')"
        )
        db.execute('DELETE FROM settings')
        db.executemany(
            'INSERT INTO settings (key, value) VALUES (?, ?)',
            _default_settings_snapshot,
        )
        db.commit()


def authenticate_client(em, test_client) -> None:
    with em.app.app_context():
        session_version = em.get_login_session_version()
    with test_client.session_transaction() as sess:
        sess['logged_in'] = True
        sess[em.LOGIN_SESSION_EXPIRATION_KEY] = em.LOGIN_SESSION_PERMANENT_OPTION
        sess['login_session_version'] = session_version


@pytest.fixture
def app_mod():
    em = _get_app_module()
    prev_testing = em.app.config.get('TESTING')
    prev_propagate = em.app.config.get('PROPAGATE_EXCEPTIONS')
    prev_csrf = em.app.config.get('WTF_CSRF_ENABLED')
    prev_csrf_default = em.app.config.get('WTF_CSRF_CHECK_DEFAULT')
    prev_wsgi = em.app.wsgi_app

    em.app.config['TESTING'] = True
    em.app.config['WTF_CSRF_ENABLED'] = False
    _reset_database(em)
    _reset_runtime_state(em)
    try:
        yield em
    finally:
        _reset_runtime_state(em)
        em.app.wsgi_app = prev_wsgi
        em.app.config['TESTING'] = prev_testing
        em.app.config['PROPAGATE_EXCEPTIONS'] = prev_propagate
        if prev_csrf is None:
            em.app.config.pop('WTF_CSRF_ENABLED', None)
        else:
            em.app.config['WTF_CSRF_ENABLED'] = prev_csrf
        if prev_csrf_default is None:
            em.app.config.pop('WTF_CSRF_CHECK_DEFAULT', None)
        else:
            em.app.config['WTF_CSRF_CHECK_DEFAULT'] = prev_csrf_default


@pytest.fixture
def client(app_mod):
    test_client = app_mod.app.test_client()
    authenticate_client(app_mod, test_client)
    return test_client


@pytest.fixture
def anon_client(app_mod):
    return app_mod.app.test_client()


@pytest.fixture
def login_client(app_mod):
    def _login(test_client):
        authenticate_client(app_mod, test_client)
        return test_client
    return _login


@pytest.fixture
def seed_group(app_mod):
    def _seed(
        name: str,
        *,
        description: str = '',
        color: str = '#2563eb',
        proxy_url: str = '',
        fallback_proxy_url_1: str = '',
        fallback_proxy_url_2: str = '',
        parent_id: Optional[int] = None,
    ) -> int:
        with app_mod.app.app_context():
            gid = app_mod.add_group(
                name,
                description,
                color,
                proxy_url,
                fallback_proxy_url_1,
                fallback_proxy_url_2,
                parent_id=parent_id,
            )
            assert gid is not None, f'Failed to create group {name!r}'
            return int(gid)
    return _seed


@pytest.fixture
def seed_account(app_mod):
    def _seed(
        email: str = 'user@outlook.com',
        *,
        password: str = 'password123',
        client_id: str = 'client-id',
        refresh_token: str = 'refresh-token',
        group_id: int = 1,
        remark: str = '',
        status: str = 'active',
        account_type: str = 'outlook',
        provider: str = 'outlook',
        imap_host: str = '',
        imap_port: int = 993,
        imap_password: str = '',
        proxy_url: str = '',
        fallback_proxy_url_1: str = '',
        fallback_proxy_url_2: str = '',
        authorizationtype: str = '',
        sort_order: Optional[int] = None,
    ) -> Dict[str, Any]:
        with app_mod.app.app_context():
            added = app_mod.add_account(
                email,
                password,
                client_id,
                refresh_token,
                group_id=group_id,
                remark=remark,
                account_type=account_type,
                provider=provider,
                imap_host=imap_host,
                imap_port=imap_port,
                imap_password=imap_password,
            )
            assert added, f'Failed to add account {email!r}'
            acc = app_mod.get_account_by_email(email)
            updates = []
            params = []
            if status != 'active':
                updates.append('status = ?')
                params.append(status)
            if proxy_url:
                updates.append('proxy_url = ?')
                params.append(app_mod.encrypt_data(proxy_url))
            if fallback_proxy_url_1:
                updates.append('fallback_proxy_url_1 = ?')
                params.append(app_mod.encrypt_data(fallback_proxy_url_1))
            if fallback_proxy_url_2:
                updates.append('fallback_proxy_url_2 = ?')
                params.append(app_mod.encrypt_data(fallback_proxy_url_2))
            if authorizationtype:
                updates.append('authorizationtype = ?')
                params.append(authorizationtype)
            if sort_order is not None:
                updates.append('sort_order = ?')
                params.append(sort_order)
            if updates:
                db = app_mod.get_db()
                params.append(acc['id'])
                db.execute(f"UPDATE accounts SET {', '.join(updates)} WHERE id = ?", params)
                db.commit()
                acc = app_mod.get_account_by_id(acc['id'])
            return acc
    return _seed


@pytest.fixture
def seed_cf_channel(app_mod):
    def _seed(
        name: str = 'cfmail-us',
        *,
        worker_domain: Optional[str] = None,
        email_domains: Optional[str] = None,
        admin_password: Optional[str] = None,
        enabled: bool = True,
        is_default: bool = False,
    ) -> int:
        with app_mod.app.app_context():
            channel_id, error = app_mod.create_cloudflare_channel(
                name=name,
                worker_domain=worker_domain or f'{name}.example.workers.dev',
                email_domains=(
                    email_domains
                    if email_domains is not None
                    else f'{name}.example.com, alt-{name}.example.com'
                ),
                admin_password=admin_password or f'{name}-admin',
                enabled=enabled,
                is_default=is_default,
            )
            assert error is None, error
            assert channel_id is not None
            return int(channel_id)
    return _seed
