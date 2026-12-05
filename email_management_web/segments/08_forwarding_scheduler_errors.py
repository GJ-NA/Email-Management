from __future__ import annotations

import sys
import time

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any, Dict, Optional

from werkzeug.exceptions import HTTPException

if TYPE_CHECKING:
    # These segmented files are executed into the shared `email_management`
    # globals at runtime. Importing from the assembled module keeps IDE
    # inspections from flagging the shared names as unresolved.
    from email_management import *  # noqa: F403


# ==================== 定时任务调度器 ====================

CONSOLE_SYMBOL_REPLACEMENTS = str.maketrans({
    '✓': '[OK] ',
    '⚠': '[WARN] ',
})

def safe_console_print(*args: Any, sep: str = ' ', end: str = '\n',
                       file: Any = None, flush: bool = False) -> None:
    stream = sys.stdout if file is None else file
    text = sep.join(str(arg) for arg in args).translate(CONSOLE_SYMBOL_REPLACEMENTS)
    try:
        print(text, sep=sep, end=end, file=stream, flush=flush)
    except UnicodeEncodeError:
        encoding = getattr(stream, 'encoding', None) or 'utf-8'
        fallback = text.encode(encoding, errors='backslashreplace').decode(encoding)
        print(fallback, sep=sep, end=end, file=stream, flush=flush)


def get_bool_setting(key: str, default: bool = False) -> bool:
    value = str(get_setting(key, 'true' if default else 'false')).strip().lower()
    return value in ('1', 'true', 'yes', 'on')


def init_scheduler():
    """初始化定时任务调度器"""
    global scheduler_instance

    with scheduler_lock:
        if scheduler_instance is not None:
            return scheduler_instance

        try:
            from apscheduler.schedulers.background import BackgroundScheduler
            from apscheduler.triggers.cron import CronTrigger
            import atexit

            with app.app_context():
                app_timezone = get_app_timezone()
                app_tzinfo = get_app_timezone_info()
                scheduler = BackgroundScheduler(timezone=app_tzinfo)
                enable_scheduled = get_setting('enable_scheduled_refresh', 'true').lower() == 'true'
                jobs_added = False

                if enable_scheduled:
                    use_cron = get_setting('use_cron_schedule', 'false').lower() == 'true'
                    token_job_added = False

                    if use_cron:
                        cron_expr = get_setting('refresh_cron', '0 2 * * *')
                        try:
                            from croniter import croniter
                            from datetime import datetime
                            croniter(cron_expr, datetime.now(app_tzinfo))

                            parts = cron_expr.split()
                            if len(parts) == 5:
                                minute, hour, day, month, day_of_week = parts
                                trigger = CronTrigger(
                                    minute=minute,
                                    hour=hour,
                                    day=day,
                                    month=month,
                                    day_of_week=day_of_week,
                                    timezone=app_tzinfo
                                )
                                scheduler.add_job(
                                    func=scheduled_refresh_task,
                                    trigger=trigger,
                                    id='token_refresh',
                                    name='Token 定时刷新',
                                    replace_existing=True
                                )
                                token_job_added = True
                                jobs_added = True
                                safe_console_print(f"✓ 定时刷新任务已启动：Cron 表达式 '{cron_expr}'")
                            else:
                                safe_console_print("⚠ Cron 表达式格式错误，回退到默认配置")
                        except Exception as e:
                            safe_console_print(f"⚠ Cron 表达式解析失败: {str(e)}，回退到默认配置")

                    if not token_job_added:
                        refresh_interval_days = int(get_setting('refresh_interval_days', '30'))
                        scheduler.add_job(
                            func=scheduled_refresh_task,
                            trigger=CronTrigger(hour=2, minute=0, timezone=app_tzinfo),
                            id='token_refresh',
                            name='Token 定时刷新',
                            replace_existing=True
                        )
                        jobs_added = True
                        safe_console_print(f"✓ 定时刷新任务已启动：每天凌晨 2:00 检查刷新（周期：{refresh_interval_days} 天）")
                else:
                    safe_console_print("✓ 定时刷新已禁用")

                if not jobs_added:
                    return None

                scheduler.start()
                scheduler_instance = scheduler
                safe_console_print(f"✓ 定时任务调度器已启动（时区：{app_timezone}）")

            atexit.register(shutdown_scheduler)

            return scheduler_instance
        except ImportError:
            safe_console_print("⚠ APScheduler 未安装，定时任务功能不可用")
            safe_console_print("  安装命令：pip install APScheduler>=3.10.0")
            return None
        except Exception as e:
            safe_console_print(f"⚠ 定时任务初始化失败：{str(e)}")
            return None


def shutdown_scheduler():
    """关闭定时任务调度器。"""
    global scheduler_instance

    with scheduler_lock:
        if scheduler_instance is None:
            return
        try:
            scheduler_instance.shutdown(wait=False)
        except Exception:
            pass
        scheduler_instance = None


def reload_scheduler():
    """根据最新数据库设置重新加载调度任务。"""
    if os.getenv('WERKZEUG_RUN_MAIN') == 'false':
        return None
    if app.config.get('TESTING') and scheduler_instance is None:
        return None
    shutdown_scheduler()
    return init_scheduler()


def ensure_scheduler_started():
    """确保调度器已启动（兼容 gunicorn / docker compose）"""
    if os.getenv('WERKZEUG_RUN_MAIN') == 'false':
        return None
    return init_scheduler()


def scheduled_refresh_task():
    """定时刷新任务（由调度器调用）"""
    from datetime import datetime, timedelta

    try:
        with app.app_context():
            enable_scheduled = get_setting('enable_scheduled_refresh', 'true').lower() == 'true'

            if not enable_scheduled:
                safe_console_print(f"[定时任务] 定时刷新已禁用，跳过执行")
                return

            use_cron = get_setting('use_cron_schedule', 'false').lower() == 'true'

            if use_cron:
                safe_console_print(f"[定时任务] 使用 Cron 调度，直接执行刷新...")
                trigger_refresh_internal()
                safe_console_print(f"[定时任务] Token 刷新完成")
                return

            refresh_interval_days = int(get_setting('refresh_interval_days', '30'))
            last_refresh = build_refresh_stats().get('last_refresh_time')

        if last_refresh:
            last_refresh_time = datetime.fromisoformat(str(last_refresh).replace('Z', '+00:00'))
            if last_refresh_time.tzinfo is not None:
                last_refresh_time = last_refresh_time.astimezone(timezone.utc).replace(tzinfo=None)
            next_refresh_time = last_refresh_time + timedelta(days=refresh_interval_days)
            now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
            if now_utc < next_refresh_time:
                safe_console_print(f"[定时任务] 距离上次刷新未满 {refresh_interval_days} 天，跳过本次刷新")
                return

        safe_console_print(f"[定时任务] 开始执行 Token 刷新...")
        trigger_refresh_internal()
        safe_console_print(f"[定时任务] Token 刷新完成")

    except Exception as e:
        safe_console_print(f"[定时任务] 执行失败：{str(e)}")


ensure_scheduler_started()


def trigger_refresh_internal():
    """内部触发刷新（不通过 HTTP）"""
    try:
        result = run_full_refresh('scheduled', 'scheduled')
    except TokenRefreshInProgressError as exc:
        safe_console_print(f"[定时任务] 跳过执行：{str(exc)}")
        return {
            'type': 'conflict',
            'total': 0,
            'success_count': 0,
            'failed_count': 0,
            'message': str(exc),
        }
    safe_console_print(f"[定时任务] 刷新结果：总计 {result['total']}，成功 {result['success_count']}，失败 {result['failed_count']}")
    return result


# ==================== 错误处理 ====================

def api_update_account_v2(account_id):
    data = request.json or {}

    if 'status' in data and len(data) == 1:
        return api_update_account_status(account_id, data['status'])

    current_account = get_account_by_id(account_id) or {}
    email_addr = (data.get('email', '') or '').strip()
    password = data['password'] if 'password' in data else current_account.get('password', '')
    client_id = (data.get('client_id', '') or '').strip()
    refresh_token = (data.get('refresh_token', '') or '').strip()
    account_type = (data.get('account_type', 'outlook') or 'outlook').strip().lower()
    provider = (data.get('provider', 'outlook') or 'outlook').strip().lower()
    authorizationtype_provided = 'authorizationtype' in data or 'authorization_type' in data
    authorizationtype = data.get(
        'authorizationtype',
        data.get('authorization_type', current_account.get('authorizationtype', '')),
    )
    imap_host = (data.get('imap_host', '') or '').strip()
    imap_password = data['imap_password'] if 'imap_password' in data else current_account.get('imap_password', '')
    group_id = data.get('group_id', 1)
    sort_order_provided = 'sort_order' in data
    sort_order = parse_account_sort_order_input(data.get('sort_order')) if 'sort_order' in data else None
    remark = sanitize_input(data.get('remark', ''), max_length=200)
    status = data.get('status', 'active')
    forward_enabled = bool(data.get('forward_enabled', False))
    proxy_url = str(data.get('proxy_url', current_account.get('proxy_url', '')) or '').strip()
    fallback_proxy_url_1 = str(
        data.get('fallback_proxy_url_1', current_account.get('fallback_proxy_url_1', '')) or ''
    ).strip()
    fallback_proxy_url_2 = str(
        data.get('fallback_proxy_url_2', current_account.get('fallback_proxy_url_2', '')) or ''
    ).strip()
    aliases_provided = 'aliases' in data
    aliases = parse_alias_payload(data.get('aliases', [])) if aliases_provided else []
    tag_ids_provided = 'tag_ids' in data
    normalized_tag_ids = normalize_tag_ids_input(data.get('tag_ids', [])) if tag_ids_provided else []
    previous_tag_ids = get_account_tag_ids(account_id) if tag_ids_provided else set()
    sort_order_changed = (
        sort_order_provided
        and sort_order != parse_account_sort_order_input(current_account.get('sort_order'))
    )

    try:
        group_id = int(group_id or 1)
    except (TypeError, ValueError):
        group_id = 1

    try:
        imap_port = int(data.get('imap_port', 993) or 993)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'IMAP 端口无效'})

    provider_meta = get_provider_meta(provider, email_addr)
    account_type = normalize_mail_account_type(account_type, provider_meta['key'], email_addr)
    is_outlook = account_type == 'outlook' or provider_meta['key'] == 'outlook'
    is_pop3 = account_type == 'pop3'

    if is_outlook:
        if not email_addr or not client_id or not refresh_token:
            return jsonify({'success': False, 'error': '邮箱、Client ID 和 Refresh Token 不能为空'})
        account_type = 'outlook'
        provider = 'outlook'
        imap_host = IMAP_SERVER_NEW
        imap_port = IMAP_PORT
        imap_password = ''
        authorizationtype = authorizationtype if authorizationtype_provided else current_account.get('authorizationtype', '')
    else:
        if not email_addr or not imap_password:
            credential_label = 'POP3 授权码' if is_pop3 else 'IMAP 密码'
            return jsonify({'success': False, 'error': f'邮箱和{credential_label}不能为空'})
        account_type = 'pop3' if is_pop3 else 'imap'
        provider = provider_meta['key']
        client_id = ''
        refresh_token = ''
        password = ''
        authorizationtype = ''
        if provider == 'custom':
            if not imap_host:
                protocol_label = 'POP3' if is_pop3 else 'IMAP'
                return jsonify({'success': False, 'error': f'自定义 {protocol_label} 必须填写服务器地址'})
        else:
            connection_meta = get_provider_connection_meta(provider, email_addr, account_type)
            if not connection_meta.get('host'):
                return jsonify({'success': False, 'error': f'{provider_meta.get("label", provider)}不支持{account_type.upper()}收件协议'})
            imap_host = connection_meta.get('host', '')
            imap_port = int(connection_meta.get('port', 993) or 993)

    if aliases_provided:
        _, alias_errors = validate_account_aliases(account_id, email_addr, aliases)
        if alias_errors:
            return jsonify({'success': False, 'error': '；'.join(alias_errors), 'errors': alias_errors})

    try:
        for label, p_url in (
            ('主代理地址', proxy_url),
            ('备用代理 1', fallback_proxy_url_1),
            ('备用代理 2', fallback_proxy_url_2),
        ):
            if p_url:
                validate_proxy_url_outbound(p_url, label)
        if not is_outlook and provider == 'custom' and imap_host:
            validate_outbound_host(imap_host, '自定义邮件服务器地址')
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    if update_account(
        account_id,
        email_addr,
        password,
        client_id,
        refresh_token,
        group_id,
        sort_order,
        remark,
        status,
        account_type,
        provider,
        imap_host,
        imap_port,
        imap_password,
        forward_enabled,
        proxy_url,
        fallback_proxy_url_1,
        fallback_proxy_url_2,
        authorizationtype=authorizationtype,
    ):
        cleaned_aliases = get_account_aliases(account_id)
        db = get_db()
        if aliases_provided:
            alias_success, cleaned_aliases, alias_errors = replace_account_aliases(account_id, email_addr, aliases, db)
            if not alias_success:
                db.rollback()
                return jsonify({'success': False, 'error': '；'.join(alias_errors), 'errors': alias_errors})
        if tag_ids_provided:
            db.execute('DELETE FROM account_tags WHERE account_id = ?', (account_id,))
            for tid in normalized_tag_ids:
                db.execute(
                    'INSERT OR IGNORE INTO account_tags (account_id, tag_id) VALUES (?, ?)',
                    (account_id, tid)
                )
            if get_account_tag_ids(account_id, db) != previous_tag_ids and not sort_order_changed:
                sync_account_sort_order_with_tags(account_id, db)
        db.commit()
        return jsonify({'success': True, 'message': '账号更新成功', 'aliases': cleaned_aliases})
    return jsonify({'success': False, 'error': '更新失败'})


def add_resolved_account_metadata(result: Dict[str, Any], requested_email: str,
                                  account: Dict[str, Any]) -> Dict[str, Any]:
    result['requested_email'] = requested_email
    result['resolved_email'] = account.get('email', '')
    if account.get('resolved_query_email'):
        result['resolved_query_email'] = account.get('resolved_query_email')
        result['fallback_used'] = bool(account.get('fallback_used'))
        result['fallback_email'] = account.get('fallback_email', '')
    if account.get('matched_alias'):
        result['matched_alias'] = account.get('matched_alias')
    return result


def get_email_filter_args() -> tuple[str, str, str]:
    return (
        get_query_arg_preserve_plus('subject_contains', '').strip().lower(),
        get_query_arg_preserve_plus('from_contains', '').strip().lower(),
        get_query_arg_preserve_plus('keyword', '').strip().lower(),
    )


def apply_email_list_filters(account: Dict[str, Any], result: Dict[str, Any],
                             local_retention_request: bool,
                             subject_contains: str, from_contains: str,
                             keyword: str) -> None:
    if not (subject_contains or from_contains or keyword):
        return
    if local_retention_request:
        result['emails'] = [
            item for item in result.get('emails', [])
            if email_matches_local_retention_filters(
                item, subject_contains, from_contains, keyword
            )
        ]
        return
    result['emails'] = [
        item for item in result.get('emails', [])
        if email_matches_filters(account, item, subject_contains, from_contains, keyword)
    ]


def handle_local_retention_list_request(account: Dict[str, Any], requested_email: str,
                                        folder: str, subject_contains: str,
                                        from_contains: str, keyword: str):
    skip = parse_non_negative_int(request.args.get('skip', 0), 0)
    top = parse_non_negative_int(request.args.get('top', 30), 30, 200)
    if not is_normal_mail_local_retention_enabled():
        result = {
            'success': True,
            'emails': [],
            'has_more': False,
            'count': 0,
            'method': 'Local Retention',
            'source': 'local_retention_disabled',
            'request_method': 'local',
            'local_retention': False,
            'local_retention_enabled': False,
            'message': '本地存储未启用',
            'folder': folder,
        }
        add_resolved_account_metadata(result, requested_email, account)
        return jsonify(result)
    result = fetch_retained_normal_mail_list(
        account,
        folder,
        skip,
        top,
        include_body=bool(keyword),
        subject_contains=subject_contains,
        from_contains=from_contains,
        keyword=keyword,
    )
    if result.get('success'):
        add_resolved_account_metadata(result, requested_email, account)
    return jsonify(result)


def handle_remote_email_list_request(account: Dict[str, Any], requested_email: str,
                                     folder: str, subject_contains: str,
                                     from_contains: str, keyword: str):
    skip = parse_non_negative_int(request.args.get('skip', 0), 0)
    top = parse_non_negative_int(request.args.get('top', 30), 30, 30)
    result = fetch_account_emails(account, folder, skip, top)
    if result.get('success'):
        if is_normal_mail_local_retention_enabled():
            if skip == 0:
                new_message_ids = find_new_retained_normal_mail_identifiers(
                    account, folder, result.get('emails', [])
                )
                result['new_count'] = len(new_message_ids)
                result['new_message_ids'] = new_message_ids
            upsert_retained_normal_mail_list_items(account, folder, result.get('emails', []))
        apply_email_list_filters(
            account, result, False, subject_contains, from_contains, keyword
        )
        add_resolved_account_metadata(result, requested_email, account)
    return jsonify(result)


def api_get_emails_v2(email_addr):
    requested_email = str(email_addr or '').strip()
    account = resolve_account_for_email_api(requested_email)
    if not account:
        error_payload = build_error_payload(
            "ACCOUNT_NOT_FOUND",
            "账号不存在",
            "NotFoundError",
            404,
            f"email={requested_email}"
        )
        return jsonify({'success': False, 'error': error_payload})

    folder = normalize_folder_name(request.args.get('folder', 'inbox'))
    subject_contains, from_contains, keyword = get_email_filter_args()
    if is_local_retention_request():
        return handle_local_retention_list_request(
            account, requested_email, folder, subject_contains, from_contains, keyword
        )
    return handle_remote_email_list_request(
        account, requested_email, folder, subject_contains, from_contains, keyword
    )


EXTERNAL_KEYWORD_DETAIL_FETCH_CAP = 10


def api_external_get_emails_v2():
    email_addr = get_query_arg_preserve_plus('email', '').strip()
    folder = normalize_folder_name(request.args.get('folder', 'inbox'))
    skip = parse_non_negative_int(request.args.get('skip', 0), 0)
    top = parse_non_negative_int(request.args.get('top', 1), 1, 30)
    subject_contains = get_query_arg_preserve_plus('subject_contains', '').strip().lower()
    from_contains = get_query_arg_preserve_plus('from_contains', '').strip().lower()
    keyword = get_query_arg_preserve_plus('keyword', '').strip().lower()

    if not email_addr:
        return jsonify({'success': False, 'error': '缺少 email 参数'}), 400

    valid_folders = sorted(VALID_MAIL_FOLDERS)
    if folder not in VALID_MAIL_FOLDERS:
        return jsonify({'success': False, 'error': f'folder 参数无效，仅支持 {", ".join(valid_folders)}'}), 400

    account = resolve_account_for_email_api(email_addr)
    if not account:
        return jsonify({'success': False, 'error': '邮箱账号不存在'}), 404
    result = fetch_account_emails(account, folder, skip, top)
    if result.get('success'):
        if subject_contains or from_contains or keyword:
            detail_budget = [EXTERNAL_KEYWORD_DETAIL_FETCH_CAP]
            result['emails'] = [
                item for item in result.get('emails', [])
                if email_matches_filters(
                    account, item, subject_contains, from_contains, keyword,
                    detail_fetch_budget=detail_budget,
                )
            ]
        result['requested_email'] = email_addr
        result['resolved_email'] = account.get('email', '')
        if account.get('resolved_query_email'):
            result['resolved_query_email'] = account.get('resolved_query_email')
            result['fallback_used'] = bool(account.get('fallback_used'))
            result['fallback_email'] = account.get('fallback_email', '')
        if account.get('matched_alias'):
            result['matched_alias'] = account.get('matched_alias')
    return jsonify(result)


def email_matches_filters(account: Dict[str, Any], item: Dict[str, Any],
                          subject_contains: str = '', from_contains: str = '',
                          keyword: str = '',
                          detail_fetch_budget: Optional[List[int]] = None) -> bool:
    subject = str(item.get('subject', '') or '')
    sender = str(item.get('from', '') or '')
    preview = str(item.get('body_preview', '') or '')

    if subject_contains and subject_contains not in subject.lower():
        return False
    if from_contains and from_contains not in sender.lower():
        return False
    if not keyword:
        return True

    base_text = '\n'.join([subject, preview]).lower()
    if keyword in base_text:
        return True

    cached_body = str(item.get('body') or '')
    if cached_body and keyword in strip_html_content(cached_body).lower():
        return True

    if detail_fetch_budget is not None:
        if detail_fetch_budget[0] <= 0:
            return False
        detail_fetch_budget[0] -= 1

    proxy_url = get_account_proxy_url(account)
    fallback_proxy_urls = get_account_proxy_failover_urls(account)
    account_type = normalize_mail_account_type(
        account.get('account_type'), account.get('provider', ''), account.get('email', '')
    )
    if account_type == 'pop3':
        detail_payload = get_email_detail_pop3_result(
            account['email'],
            account.get('imap_password', ''),
            account.get('imap_host', ''),
            account.get('imap_port', 995),
            str(item.get('id', '')),
            item.get('folder', 'inbox'),
            account.get('provider', '163'),
            proxy_url,
        )
        if detail_payload and detail_payload.get('success'):
            body = str((detail_payload.get('email') or {}).get('body', '') or '')
            return keyword in strip_html_content(body).lower()
        return False
    if account_type == 'imap':
        detail_payload = get_email_detail_imap_generic_result(
            account['email'],
            account.get('imap_password', ''),
            account.get('imap_host', ''),
            account.get('imap_port', 993),
            str(item.get('id', '')),
            item.get('folder', 'inbox'),
            account.get('provider', 'custom'),
            proxy_url
        )
        if detail_payload and detail_payload.get('success'):
            body = str((detail_payload.get('email') or {}).get('body', '') or '')
            return keyword in strip_html_content(body).lower()
        return False

    item_id_mode = str(item.get('id_mode') or item.get('idMode') or '').strip().lower()
    if item_id_mode in {'uid', 'sequence'}:
        detail = get_email_detail_imap(
            account.get('email', ''),
            account.get('client_id', ''),
            account.get('refresh_token', ''),
            str(item.get('id', '')),
            item.get('folder', 'inbox'),
            proxy_url,
            fallback_proxy_urls,
            'uid' if item_id_mode == 'uid' else 'sequence',
        )
        if not detail:
            return False
        body = str(detail.get('body', '') or '')
        return keyword in strip_html_content(body).lower()

    detail = get_email_detail_graph(
        account.get('client_id', ''),
        account.get('refresh_token', ''),
        str(item.get('id', '')),
        proxy_url,
        fallback_proxy_urls,
    )
    if not detail:
        return False
    body = str((detail.get('body') or {}).get('content', '') or '')
    return keyword in strip_html_content(body).lower()


app.view_functions['api_update_account'] = login_required(api_update_account_v2)
app.view_functions['api_get_emails'] = login_required(api_get_emails_v2)
app.view_functions['api_external_get_emails'] = api_key_required(api_external_get_emails_v2)

assert_endpoint_protection('api_update_account', '_requires_login', 'login_required')
assert_endpoint_protection('api_get_emails', '_requires_login', 'login_required')
assert_endpoint_protection('api_external_get_emails', '_requires_api_key', 'api_key_required')


def is_csrf_bad_request(error) -> bool:
    """识别 CSRF 触发的 400，避免被通用文案吞掉导致前端无法自动重试。"""
    if CSRF_AVAILABLE:
        try:
            from flask_wtf.csrf import CSRFError
        except Exception:
            CSRFError = None  # type: ignore[misc, assignment]
        if CSRFError is not None and isinstance(error, CSRFError):
            return True

    description = str(getattr(error, 'description', '') or error or '')
    return 'csrf' in description.lower()


@app.errorhandler(400)
def bad_request(error):
    """处理400错误"""
    safe_console_print(f"400 Bad Request: {error}")
    description = str(getattr(error, 'description', '') or error or '').strip()
    if is_csrf_bad_request(error):
        return jsonify({
            'success': False,
            'error': 'CSRF 校验失败，请刷新页面后重试',
            'csrf_error': True,
            'details': description or 'CSRF validation failed',
        }), 400
    return jsonify({'success': False, 'error': '请求格式错误'}), 400


@app.errorhandler(Exception)
def handle_exception(error):
    """处理未捕获的异常（不向客户端暴露内部异常细节）"""
    if isinstance(error, HTTPException):
        return jsonify({'success': False, 'error': error.description}), error.code

    trace_id = generate_trace_id()
    safe_console_print(f"Unhandled exception [{trace_id}]: {sanitize_error_details(str(error))}")
    app.logger.exception('Unhandled exception [%s]: %s', trace_id, sanitize_error_details(str(error)))
    return jsonify({
        'success': False,
        'error': '服务器内部错误，请稍后重试',
        'trace_id': trace_id,
    }), 500
