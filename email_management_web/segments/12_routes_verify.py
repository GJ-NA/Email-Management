"""Batch mailbox verification inspired by outlook-mail-helper.

The verifier runs outside the request thread and only writes status fields from
the main worker thread. It deliberately reuses the existing Graph/IMAP helpers
and account encryption instead of introducing a second credential database.
"""

from __future__ import annotations

# The segmented app intentionally resolves these names from shared globals.
# Keep Ruff focused on issues that are meaningful for this execution model.
# ruff: noqa: F405

import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from typing import TYPE_CHECKING, Any, Dict, List

if TYPE_CHECKING:
    # Segments are executed in the shared email_management globals at runtime.
    # This import keeps IDE and Ruff checks aware of those shared names.
    from email_management import *  # noqa: F403


verify_tasks: Dict[str, Dict[str, Any]] = {}
verify_tasks_lock = threading.Lock()
verify_schema_lock = threading.Lock()
VERIFY_TASK_TTL_SECONDS = 3600
VERIFY_MAX_ACCOUNTS = 5000
VERIFY_MAX_CONCURRENT_TASKS = 5
VERIFY_CONCURRENCY_DEFAULT = 8
VERIFY_CONCURRENCY_MAX = 16
VERIFY_TRANSIENT_RETRY_BACKOFF_SECONDS = 0.8
VERIFY_NETWORK_RECHECK_WORKERS = 2
VERIFY_NETWORK_RECHECK_COOLDOWN_SECONDS = 1.5
VERIFY_IMAP_PROBE_TIMEOUT_SECONDS = max(
    5.0,
    min(float(IMAP_TIMEOUT), float(os.getenv('VERIFY_IMAP_PROBE_TIMEOUT', '15'))),
)


def ensure_verify_columns() -> None:
    # init_db() normally performs this migration. Keep this defensive check for
    # older databases, but serialize it so concurrent requests cannot race on
    # PRAGMA table_info followed by ALTER TABLE.
    with verify_schema_lock:
        conn = sqlite3.connect(DATABASE, timeout=30)
        conn.execute('PRAGMA busy_timeout = 30000')
        try:
            columns = {row[1] for row in conn.execute('PRAGMA table_info(accounts)').fetchall()}
            additions = {
                'last_verify_at': 'TEXT',
                'verify_status': "TEXT DEFAULT 'unknown'",
                'verify_imap_status': "TEXT DEFAULT 'not_run'",
                'verify_error': 'TEXT',
                'verify_latency_ms': 'INTEGER',
            }
            for name, definition in additions.items():
                if name in columns:
                    continue
                try:
                    conn.execute(f'ALTER TABLE accounts ADD COLUMN {name} {definition}')
                except sqlite3.OperationalError as exc:
                    # A second process may have completed the same migration
                    # after the PRAGMA check. Treat only that race as benign.
                    if 'duplicate column name' not in str(exc).lower():
                        raise
            conn.commit()
        finally:
            conn.close()


def get_verify_max_workers(db_conn=None) -> int:
    """Return a bounded worker count (env override -> DB setting -> default 8)."""
    env_value = os.getenv('VERIFY_CONCURRENCY')
    if env_value is not None:
        try:
            configured = int(str(env_value).strip())
        except (TypeError, ValueError):
            configured = VERIFY_CONCURRENCY_DEFAULT
        return max(1, min(VERIFY_CONCURRENCY_MAX, configured))

    if db_conn is not None:
        try:
            row = db_conn.execute(
                "SELECT value FROM settings WHERE key = 'verify_concurrency'"
            ).fetchone()
            if row and row[0] not in (None, ''):
                configured = int(str(row[0]).strip())
                return max(1, min(VERIFY_CONCURRENCY_MAX, configured))
        except Exception:
            pass
    return VERIFY_CONCURRENCY_DEFAULT


def prune_verify_tasks() -> None:
    cutoff = time.time() - VERIFY_TASK_TTL_SECONDS
    for task_id in list(verify_tasks):
        task = verify_tasks[task_id]
        if task.get('updated_at', 0) < cutoff:
            verify_tasks.pop(task_id, None)


def finalize_verify_result(result: Dict[str, Any], started: float) -> Dict[str, Any]:
    result['latency_ms'] = int((time.perf_counter() - started) * 1000)
    return result


def load_verify_accounts(account_ids: List[int]) -> List[Dict[str, Any]]:
    if not account_ids:
        return []
    placeholders = ','.join('?' for _ in account_ids)
    conn = sqlite3.connect(DATABASE, timeout=30)
    conn.execute('PRAGMA busy_timeout = 30000')
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            f'''
            SELECT id, email, password, client_id, refresh_token,
                   group_id, account_type, provider, proxy_url,
                   fallback_proxy_url_1, fallback_proxy_url_2,
                   imap_host, imap_port, imap_password, authorizationtype
            FROM accounts
            WHERE id IN ({placeholders})
            ''',
            tuple(account_ids),
        ).fetchall()
        order = {account_id: index for index, account_id in enumerate(account_ids)}
        accounts = []
        for row in rows:
            account_dict = dict(row)
            resolved_proxy = get_account_resolved_proxy_config(account_dict, db=conn)
            account_dict['proxy_url'] = resolved_proxy.get('proxy_url', '') or ''
            account_dict['fallback_proxy_url_1'] = resolved_proxy.get('fallback_proxy_url_1', '') or ''
            account_dict['fallback_proxy_url_2'] = resolved_proxy.get('fallback_proxy_url_2', '') or ''
            account_dict['_proxy_resolved'] = True
            accounts.append(account_dict)
        return sorted(accounts, key=lambda row: order.get(row['id'], 999999))
    finally:
        conn.close()


def verify_one_account(account: Dict[str, Any], probe_imap: bool) -> Dict[str, Any]:
    started = time.perf_counter()
    account_id = int(account['id'])
    email = str(account.get('email') or '')
    client_id = str(account.get('client_id') or '').strip()
    encrypted_refresh_token = str(account.get('refresh_token') or '')

    result: Dict[str, Any] = {
        'id': account_id,
        'email': email,
        'verify_status': 'invalid',
        'verify_imap_status': 'not_run',
        'error': '',
        'error_category': '',
        'rotated_refresh_token': '',
        'authorizationtype': normalize_account_authorization_type(account.get('authorizationtype')),
    }

    if account.get('_proxy_resolved'):
        proxy_url = str(account.get('proxy_url') or '').strip()
        fallback_proxy_urls = [
            str(account.get('fallback_proxy_url_1') or '').strip(),
            str(account.get('fallback_proxy_url_2') or '').strip(),
        ]
    else:
        expanded_proxy = expand_proxy_config(
            {
                'proxy_url': str(account.get('proxy_url') or '').strip(),
                'fallback_proxy_url_1': str(account.get('fallback_proxy_url_1') or '').strip(),
                'fallback_proxy_url_2': str(account.get('fallback_proxy_url_2') or '').strip(),
            },
            email,
        )
        proxy_url = expanded_proxy.get('proxy_url', '') or ''
        fallback_proxy_urls = [
            expanded_proxy.get('fallback_proxy_url_1', '') or '',
            expanded_proxy.get('fallback_proxy_url_2', '') or '',
        ]

    account_type = normalize_mail_account_type(
        account.get('account_type'), account.get('provider', ''), account.get('email', '')
    )
    if account_type in {'imap', 'pop3'}:
        # 普通 IMAP/POP3 账号没有 OAuth 字段；兼容旧数据中把密码保存在
        # password 列的记录，避免在 OAuth 字段检查处被提前判为失效。
        imap_password_value = str(
            account.get('imap_password') or account.get('password') or ''
        )
        try:
            imap_password_value = decrypt_data(imap_password_value) if imap_password_value else ''
        except Exception as exc:
            result['verify_status'] = 'pop3_password_failed' if account_type == 'pop3' else 'imap_password_failed'
            result['verify_imap_status'] = 'failed'
            protocol_label = 'POP3 授权码' if account_type == 'pop3' else 'IMAP 密码'
            result['error'] = sanitize_error_details(f'解密{protocol_label}失败: {exc}')
            return finalize_verify_result(result, started)

        if not imap_password_value or not account.get('imap_host'):
            result['verify_status'] = 'invalid'
            result['verify_imap_status'] = 'not_run'
            protocol_label = 'POP3 授权码' if account_type == 'pop3' else 'IMAP 密码'
            result['error'] = f'缺少{protocol_label}或服务器地址'
            return finalize_verify_result(result, started)

        if account_type == 'pop3':
            imap_result = get_emails_pop3(
                email,
                imap_password_value,
                str(account.get('imap_host') or ''),
                int(account.get('imap_port') or 995),
                folder='inbox',
                provider=str(account.get('provider') or '163'),
                skip=0,
                top=1,
                proxy_url=proxy_url,
            )
        else:
            imap_result = get_emails_imap_generic(
                email,
                imap_password_value,
                str(account.get('imap_host') or ''),
                int(account.get('imap_port') or 993),
                folder='inbox',
                provider=str(account.get('provider') or 'custom'),
                skip=0,
                top=1,
                proxy_url=proxy_url,
            )
        if imap_result.get('success'):
            result['verify_status'] = 'pop3_password_ok' if account_type == 'pop3' else 'imap_password_ok'
            result['verify_imap_status'] = 'ok'
        else:
            if (
                account_type == 'imap'
                and normalize_provider(account.get('provider'), email) == '163'
                and is_imap_auth_failure_result(imap_result)
            ):
                pop3_result = try_163_pop3_fallback(
                    account,
                    imap_password_value,
                    skip=0,
                    top=1,
                    proxy_url=proxy_url,
                )
                if pop3_result and pop3_result.get('success'):
                    detected = mark_163_pop3_detected(pop3_result, account)
                    result['verify_status'] = 'pop3_password_ok'
                    result['verify_imap_status'] = 'ok'
                    result['error'] = ''
                    result['detected_account_type'] = detected['detected_account_type']
                    result['detected_provider'] = detected['detected_provider']
                    result['detected_imap_host'] = detected['detected_imap_host']
                    result['detected_imap_port'] = detected['detected_imap_port']
                    return finalize_verify_result(result, started)

            result['verify_status'] = 'pop3_password_failed' if account_type == 'pop3' else 'imap_password_failed'
            result['verify_imap_status'] = 'failed'
            fallback_message = 'POP3 验证失败' if account_type == 'pop3' else 'IMAP 验证失败'
            result['error'] = sanitize_error_details(str(imap_result.get('error') or fallback_message))
            if is_transient_mail_error(result['error']):
                # 瞬时网络/代理抖动时做 1 次短退避重试
                time.sleep(VERIFY_TRANSIENT_RETRY_BACKOFF_SECONDS)
                retry_imap = (
                    get_emails_pop3(
                        email, imap_password_value, str(account.get('imap_host') or ''),
                        int(account.get('imap_port') or 995), folder='inbox',
                        provider=str(account.get('provider') or '163'), skip=0, top=1, proxy_url=proxy_url,
                    )
                    if account_type == 'pop3'
                    else get_emails_imap_generic(
                        email, imap_password_value, str(account.get('imap_host') or ''),
                        int(account.get('imap_port') or 993), folder='inbox',
                        provider=str(account.get('provider') or 'custom'), skip=0, top=1, proxy_url=proxy_url,
                    )
                )
                if retry_imap.get('success'):
                    result['verify_status'] = 'pop3_password_ok' if account_type == 'pop3' else 'imap_password_ok'
                    result['verify_imap_status'] = 'ok'
                    result['error'] = ''
                    result['error_category'] = ''
                    return finalize_verify_result(result, started)
                result['error'] = sanitize_error_details(str(retry_imap.get('error') or fallback_message))
            result['error_category'] = 'network' if is_transient_mail_error(result['error']) else 'permanent'
        return finalize_verify_result(result, started)

    if not client_id or not encrypted_refresh_token:
        result['error'] = '缺少 client_id 或 refresh_token'
        return finalize_verify_result(result, started)

    try:
        refresh_token = decrypt_data(encrypted_refresh_token)
    except Exception as exc:
        result['error'] = sanitize_error_details(f'解密 refresh_token 失败: {exc}')
        return finalize_verify_result(result, started)

    def _run_oauth_validation():
        val = test_refresh_token(
            client_id,
            refresh_token,
            proxy_url,
            fallback_proxy_urls,
            authorizationtype=account.get('authorizationtype', ''),
            return_channel=True,
        )
        if isinstance(val, (tuple, list)) and len(val) >= 3:
            ok, err, rot = val[:3]
            ch = normalize_account_authorization_type(val[3]) if len(val) >= 4 else ''
            return ok, err, rot, ch
        return False, 'Token 验证返回格式无效', '', ''

    def _is_loop_rate_limit_error(error_value: Any) -> bool:
        text = str(error_value or '').lower()
        return 'aadsts50196' in text or 'client request loop' in text

    def _is_timeout_error(error_value: Any) -> bool:
        text = str(error_value or '').lower()
        return any(marker in text for marker in ('timed out', 'timeout', '超时'))

    success, error_message, rotated, successful_channel = _run_oauth_validation()
    if (
        not success
        and not is_permanent_mail_auth_error(error_message)
        and not _is_loop_rate_limit_error(error_message)
    ):
        time.sleep(VERIFY_TRANSIENT_RETRY_BACKOFF_SECONDS)
        success, error_message, rotated, successful_channel = _run_oauth_validation()

    if not success:
        result['verify_status'] = 'oauth_failed'
        result['error'] = sanitize_error_details(error_message or 'OAuth 验证失败')
        result['error_category'] = 'permanent' if is_permanent_mail_auth_error(result['error']) else 'network'
        return finalize_verify_result(result, started)

    result['verify_status'] = 'oauth_ok'
    result['rotated_refresh_token'] = rotated or ''
    result['authorizationtype'] = successful_channel or get_account_authorization_channel_order(account)[0]

    if probe_imap:
        effective_token = rotated or refresh_token
        # 尊重第一步已验证成功的通道顺序：IMAP 通道直接先测 IMAP，避免白跑一次注定失败的 Graph 请求；
        # Graph 通道直接复用第一步缓存下来的 access_token，避免重复换 Token。
        probe_order = ('imap', 'graph') if successful_channel == 'imap' else ('graph', 'imap')
        probe_errors: Dict[str, str] = {}
        probe_ok = False
        for probe_index, probe_channel in enumerate(probe_order):
            if probe_channel == 'graph':
                graph_result = get_emails_graph(
                    client_id,
                    effective_token,
                    folder='inbox',
                    skip=0,
                    top=1,
                    proxy_url=proxy_url,
                    fallback_proxy_urls=fallback_proxy_urls,
                )
                if (
                    not graph_result.get('success')
                    and probe_index == 0
                    and not is_permanent_mail_auth_error(graph_result.get('error'))
                    and not _is_loop_rate_limit_error(graph_result.get('error'))
                ):
                    time.sleep(VERIFY_TRANSIENT_RETRY_BACKOFF_SECONDS)
                    graph_result = get_emails_graph(
                        client_id,
                        effective_token,
                        folder='inbox',
                        skip=0,
                        top=1,
                        proxy_url=proxy_url,
                        fallback_proxy_urls=fallback_proxy_urls,
                    )
                if graph_result.get('success'):
                    result['verify_status'] = 'graph_ok'
                    result['authorizationtype'] = 'graph'
                    probe_ok = True
                    break
                probe_errors['graph'] = sanitize_error_details(str(graph_result.get('error') or 'Graph API 收件探测失败'))
            else:
                with imap_timeout_scope(VERIFY_IMAP_PROBE_TIMEOUT_SECONDS):
                    imap_result = get_emails_imap(
                        email,
                        client_id,
                        effective_token,
                        folder='inbox',
                        skip=0,
                        top=1,
                        proxy_url=proxy_url,
                        fallback_proxy_urls=fallback_proxy_urls,
                    )
                if (
                    not imap_result.get('success')
                    and probe_index == 0
                    and not is_permanent_mail_auth_error(imap_result.get('error'))
                    and not _is_loop_rate_limit_error(imap_result.get('error'))
                    and not _is_timeout_error(imap_result.get('error'))
                ):
                    time.sleep(VERIFY_TRANSIENT_RETRY_BACKOFF_SECONDS)
                    with imap_timeout_scope(VERIFY_IMAP_PROBE_TIMEOUT_SECONDS):
                        imap_result = get_emails_imap(
                            email,
                            client_id,
                            effective_token,
                            folder='inbox',
                            skip=0,
                            top=1,
                            proxy_url=proxy_url,
                            fallback_proxy_urls=fallback_proxy_urls,
                        )
                if imap_result.get('success'):
                    result['verify_status'] = 'imap_ok'
                    result['verify_imap_status'] = 'ok'
                    result['authorizationtype'] = 'imap'
                    probe_ok = True
                    break
                probe_errors['imap'] = sanitize_error_details(str(imap_result.get('error') or 'IMAP 收件探测失败'))

        if not probe_ok:
            result['verify_status'] = 'receive_failed'
            result['verify_imap_status'] = 'failed'
            graph_error = probe_errors.get('graph', 'Graph API 收件探测失败')
            imap_error = probe_errors.get('imap', 'IMAP 收件探测失败')
            result['error'] = f'Graph API: {graph_error}; IMAP: {imap_error}'
            # 仅按第一步已通过 OAuth 的主通道错误判定是否永久失效，避免 IMAP-only 账号因次通道 Graph 返回 invalid_grant 被误判为永久失效
            primary_probe_error = probe_errors.get(probe_order[0], result['error'])
            result['error_category'] = 'permanent' if is_permanent_mail_auth_error(primary_probe_error) else 'network'

    return finalize_verify_result(result, started)


def persist_verify_result(conn: sqlite3.Connection, result: Dict[str, Any]) -> None:
    rotated = str(result.get('rotated_refresh_token') or '').strip()
    if rotated:
        persist_rotated_refresh_token(int(result['id']), rotated, db_conn=conn)
    if result.get('detected_account_type') == 'pop3':
        conn.execute(
            '''
            UPDATE accounts
            SET account_type = ?, provider = ?, imap_host = ?, imap_port = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            ''',
            (
                'pop3',
                str(result.get('detected_provider') or '163').strip().lower(),
                str(result.get('detected_imap_host') or 'pop.163.com').strip(),
                int(result.get('detected_imap_port') or 995),
                int(result['id']),
            ),
        )
    authorizationtype = normalize_account_authorization_type(result.get('authorizationtype'))
    if authorizationtype:
        conn.execute(
            'UPDATE accounts SET authorizationtype = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (authorizationtype, int(result['id'])),
        )
    verify_status = result.get('verify_status') or 'invalid'
    if verify_status in {'oauth_ok', 'graph_ok', 'imap_ok', 'both_ok'}:
        # 验活已成功向微软续期 Token，同步更新刷新状态，避免刷新管理误判为“从未刷新”
        conn.execute(
            '''
            UPDATE accounts
            SET last_verify_at = CURRENT_TIMESTAMP,
                verify_status = ?,
                verify_imap_status = ?,
                verify_error = ?,
                verify_latency_ms = ?,
                last_refresh_at = CURRENT_TIMESTAMP,
                last_refresh_status = 'success',
                last_refresh_error = NULL,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            ''',
            (
                verify_status,
                result.get('verify_imap_status') or 'not_run',
                result.get('error') or None,
                int(result.get('latency_ms') or 0),
                int(result['id']),
            ),
        )
    else:
        conn.execute(
            '''
            UPDATE accounts
            SET last_verify_at = CURRENT_TIMESTAMP,
                verify_status = ?,
                verify_imap_status = ?,
                verify_error = ?,
                verify_latency_ms = ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            ''',
            (
                verify_status,
                result.get('verify_imap_status') or 'not_run',
                result.get('error') or None,
                int(result.get('latency_ms') or 0),
                int(result['id']),
            ),
        )


def run_verify_task(task_id: str, account_ids: List[int], probe_imap: bool) -> None:
    conn = None
    results: List[Dict[str, Any]] = []
    stop_event = None
    try:
        ensure_verify_columns()
        accounts = load_verify_accounts(account_ids)
        conn = sqlite3.connect(DATABASE, timeout=30)
        conn.execute('PRAGMA busy_timeout = 30000')
        max_workers = get_verify_max_workers(db_conn=conn)

        with verify_tasks_lock:
            task = verify_tasks.get(task_id)
            if not task:
                return
            stop_event = task.get('stop_event')
            task.update({
                'status': 'running',
                'total': len(accounts),
                'concurrency': max_workers,
                'updated_at': time.time(),
            })

        pending_commits = 0
        last_commit_at = time.monotonic()
        network_error_count = 0
        account_iter = iter(accounts)
        pending = {}

        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix='account-verify') as executor:
            while len(pending) < max_workers and not (stop_event and stop_event.is_set()):
                acc = next(account_iter, None)
                if acc is None:
                    break
                pending[executor.submit(verify_one_account, acc, probe_imap)] = acc

            while pending:
                done_futures, _ = wait(pending.keys(), return_when='FIRST_COMPLETED')
                for future in done_futures:
                    pending.pop(future, None)
                    try:
                        result = future.result()
                    except Exception as exc:
                        result = {
                            'id': 0,
                            'email': '',
                            'verify_status': 'worker_error',
                            'verify_imap_status': 'not_run',
                            'error': sanitize_error_details(str(exc)),
                            'error_category': 'network',
                            'latency_ms': 0,
                        }
                    if result.get('id'):
                        persist_verify_result(conn, result)
                        pending_commits += 1
                        now_mono = time.monotonic()
                        if pending_commits >= 8 or (now_mono - last_commit_at) >= 0.8:
                            conn.commit()
                            pending_commits = 0
                            last_commit_at = now_mono
                    if result.get('error_category') == 'network':
                        network_error_count += 1
                    public_result = {key: value for key, value in result.items() if key != 'rotated_refresh_token'}
                    results.append(public_result)
                    with verify_tasks_lock:
                        task = verify_tasks.get(task_id)
                        if task:
                            task['completed'] = len(results)
                            task['network_error_count'] = network_error_count
                            task['results'].append(public_result)
                            task['updated_at'] = time.time()

                    if not (stop_event and stop_event.is_set()):
                        acc = next(account_iter, None)
                        if acc is not None:
                            pending[executor.submit(verify_one_account, acc, probe_imap)] = acc

        if pending_commits > 0:
            conn.commit()
            pending_commits = 0

        # 第二轮低并发自动复核：仅针对首轮因非永久性错误（网络/限流/收件抖动）失败的账号，避免高并发误杀好号
        recheck_recovered_count = 0
        if not (stop_event and stop_event.is_set()):
            result_index_by_id = {
                int(item['id']): idx
                for idx, item in enumerate(results)
                if item.get('id')
            }
            recheck_ids = [
                int(item['id'])
                for item in results
                if item.get('error_category') == 'network' and int(item.get('id') or 0) > 0
            ]
            # 从数据库重新加载待复核账号，确保若首轮微软已轮换 refresh_token 则使用最新凭证
            recheck_accounts = load_verify_accounts(recheck_ids) if recheck_ids else []
            if recheck_accounts:
                with verify_tasks_lock:
                    task = verify_tasks.get(task_id)
                    if task:
                        task.update({
                            'phase': 'rechecking',
                            'recheck_total': len(recheck_accounts),
                            'recheck_completed': 0,
                            'recheck_recovered_count': 0,
                            'updated_at': time.time(),
                        })
                if VERIFY_NETWORK_RECHECK_COOLDOWN_SECONDS > 0:
                    time.sleep(VERIFY_NETWORK_RECHECK_COOLDOWN_SECONDS)

                recheck_done = 0
                recheck_workers = min(VERIFY_NETWORK_RECHECK_WORKERS, len(recheck_accounts))
                recheck_iter = iter(recheck_accounts)
                recheck_pending = {}
                with ThreadPoolExecutor(max_workers=recheck_workers, thread_name_prefix='account-verify-recheck') as executor:
                    while len(recheck_pending) < recheck_workers and not (stop_event and stop_event.is_set()):
                        acc = next(recheck_iter, None)
                        if acc is None:
                            break
                        recheck_pending[executor.submit(verify_one_account, acc, probe_imap)] = acc

                    while recheck_pending:
                        done_futures, _ = wait(recheck_pending.keys(), return_when='FIRST_COMPLETED')
                        for future in done_futures:
                            recheck_pending.pop(future, None)
                            try:
                                retry_result = future.result()
                            except Exception:
                                retry_result = None
                            recheck_done += 1
                            if retry_result and retry_result.get('id'):
                                persist_verify_result(conn, retry_result)
                                conn.commit()
                                if retry_result.get('verify_status') in {
                                    'both_ok', 'graph_ok', 'imap_ok', 'oauth_ok', 'imap_password_ok', 'pop3_password_ok'
                                }:
                                    recheck_recovered_count += 1
                                public_retry = {k: v for k, v in retry_result.items() if k != 'rotated_refresh_token'}
                                target_idx = result_index_by_id.get(int(retry_result['id']))
                                if target_idx is not None:
                                    results[target_idx] = public_retry
                                network_error_count = sum(
                                    1 for item in results if item.get('error_category') == 'network'
                                )
                                with verify_tasks_lock:
                                    task = verify_tasks.get(task_id)
                                    if task:
                                        if target_idx is not None and target_idx < len(task['results']):
                                            task['results'][target_idx] = public_retry
                                        task['network_error_count'] = network_error_count
                                        task['recheck_completed'] = recheck_done
                                        task['recheck_recovered_count'] = recheck_recovered_count
                                        task['updated_at'] = time.time()
                            if not (stop_event and stop_event.is_set()):
                                acc = next(recheck_iter, None)
                                if acc is not None:
                                    recheck_pending[executor.submit(verify_one_account, acc, probe_imap)] = acc

        final_status = 'stopped' if (stop_event and stop_event.is_set() and len(results) < len(accounts)) else 'completed'
        with verify_tasks_lock:
            task = verify_tasks.get(task_id)
            if task:
                task.update({
                    'status': final_status,
                    'phase': final_status,
                    'recheck_recovered_count': recheck_recovered_count,
                    'updated_at': time.time(),
                })
    except Exception as exc:
        with verify_tasks_lock:
            task = verify_tasks.get(task_id)
            if task:
                task.update({'status': 'failed', 'error': sanitize_error_details(str(exc)), 'updated_at': time.time()})
    finally:
        if conn is not None:
            conn.close()


@app.route('/api/accounts/verify-selected', methods=['POST'])
@login_required
def api_verify_selected_accounts():
    try:
        ensure_verify_columns()
    except Exception as exc:
        return jsonify({
            'success': False,
            'error': f'初始化验活字段失败: {sanitize_error_details(str(exc))}',
        }), 500
    data = request.get_json(silent=True) or {}
    raw_ids = data.get('account_ids') or []
    if not isinstance(raw_ids, list):
        return jsonify({'success': False, 'error': '账号列表格式错误'}), 400

    account_ids = []
    seen = set()
    for raw_id in raw_ids:
        try:
            account_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        if account_id > 0 and account_id not in seen:
            seen.add(account_id)
            account_ids.append(account_id)
    if not account_ids:
        return jsonify({'success': False, 'error': '请选择要验活的账号'}), 400
    if len(account_ids) > VERIFY_MAX_ACCOUNTS:
        return jsonify({'success': False, 'error': f'单次最多验活 {VERIFY_MAX_ACCOUNTS} 个账号'}), 400

    task_id = uuid.uuid4().hex
    probe_imap = bool(data.get('probe_imap', True))
    with verify_tasks_lock:
        prune_verify_tasks()
        active_tasks = sum(
            1 for existing in verify_tasks.values()
            if existing.get('status') in {'queued', 'running'}
        )
        if active_tasks >= VERIFY_MAX_CONCURRENT_TASKS:
            return jsonify({'success': False, 'error': '当前运行中的验活任务过多，请等待完成后重试'}), 429
        verify_tasks[task_id] = {
            'task_id': task_id,
            'status': 'queued',
            'total': len(account_ids),
            'completed': 0,
            'network_error_count': 0,
            'results': [],
            'probe_imap': probe_imap,
            'stop_event': threading.Event(),
            'stop_requested': False,
            'created_at': time.time(),
            'updated_at': time.time(),
        }

    thread = threading.Thread(
        target=run_verify_task,
        args=(task_id, account_ids, probe_imap),
        name='account-verify-task',
        daemon=True,
    )
    thread.start()
    return jsonify({
        'success': True,
        'task_id': task_id,
        'status_url': f'/api/accounts/verify-selected/{task_id}',
        'stop_url': f'/api/accounts/verify-selected/{task_id}/stop',
        'total': len(account_ids),
    })


@app.route('/api/accounts/verify-selected/<task_id>/stop', methods=['POST'])
@login_required
def api_stop_verify_selected(task_id: str):
    with verify_tasks_lock:
        prune_verify_tasks()
        task = verify_tasks.get(task_id)
        if not task:
            return jsonify({'success': False, 'error': '验活任务不存在或已过期'}), 404
        stop_event = task.get('stop_event')
        if stop_event is not None:
            stop_event.set()
        task['stop_requested'] = True
        task['updated_at'] = time.time()
    return jsonify({'success': True, 'message': '已请求停止验活，等待当前进行中的账号完成'})


@app.route('/api/accounts/verify-selected/<task_id>', methods=['GET'])
@login_required
def api_verify_selected_status(task_id: str):
    with verify_tasks_lock:
        prune_verify_tasks()
        task = verify_tasks.get(task_id)
        if not task:
            return jsonify({'success': False, 'error': '验活任务不存在或已过期'}), 404
        payload = {k: v for k, v in task.items() if k != 'stop_event'}
        payload['results'] = list(task.get('results') or [])
    payload['success'] = True
    return jsonify(payload)
