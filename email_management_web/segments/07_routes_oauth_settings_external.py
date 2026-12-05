from __future__ import annotations

import os
import sqlite3
import threading
import time

from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    # These segmented files are executed into the shared `email_management`
    # globals at runtime. Importing from the assembled module keeps IDE
    # inspections from flagging the shared names as unresolved.
    from email_management import *  # noqa: F403


# ==================== 设置管理 API ====================

def normalize_bool_setting_value(value) -> str:
    return 'true' if str(value).strip().lower() in ('1', 'true', 'yes', 'on') else 'false'


def validate_cron_expression_for_timezone(cron_expr: str, time_zone: str):
    if not cron_expr:
        return 'Cron 表达式不能为空'
    if not is_valid_app_timezone_name(time_zone):
        return 'Invalid time zone'
    try:
        from croniter import croniter
        from datetime import datetime
        croniter(cron_expr, datetime.now(ZoneInfo(time_zone)))
        return None
    except ImportError:
        return 'croniter 库未安装'
    except Exception as exc:
        return f'Cron 表达式无效: {str(exc)}'


def validate_five_field_cron_expression_for_timezone(cron_expr: str, time_zone: str):
    normalized = str(cron_expr or '').strip()
    if not normalized:
        return 'Cron 表达式不能为空'
    if len(normalized.split()) != 5:
        return '仅支持 5 段 Cron'
    return validate_cron_expression_for_timezone(normalized, time_zone)


def build_cron_preview(cron_expr: str, time_zone: str, count: int = 5):
    from croniter import croniter
    from datetime import datetime

    tzinfo = ZoneInfo(time_zone)
    base_time = datetime.now(tzinfo)
    cron = croniter(cron_expr, base_time)
    next_run = cron.get_next(datetime)
    if next_run.tzinfo is None:
        next_run = next_run.replace(tzinfo=tzinfo)

    future_runs = [next_run.isoformat()]
    for _ in range(max(0, count - 1)):
        future_run = cron.get_next(datetime)
        if future_run.tzinfo is None:
            future_run = future_run.replace(tzinfo=tzinfo)
        future_runs.append(future_run.isoformat())

    return {
        'next_run': next_run.isoformat(),
        'future_runs': future_runs,
        'time_zone': time_zone,
    }


NORMAL_MAIL_RETENTION_TEXT_COLUMNS = (
    'folder',
    'provider_message_id',
    'id_mode',
    'subject',
    'sender',
    'recipients',
    'cc',
    'received_at',
    'body_preview',
    'body',
    'body_type',
    'attachments_json',
    'list_cached_at',
    'body_cached_at',
    'last_synced_at',
    'created_at',
    'updated_at',
)


NORMAL_MAIL_RETENTION_CLEAR_STATUS_LOCK = threading.Lock()
NORMAL_MAIL_RETENTION_CLEAR_RETRY_ATTEMPTS = 3
NORMAL_MAIL_RETENTION_CLEAR_RETRY_DELAY_SECONDS = 0.05
NORMAL_MAIL_RETENTION_CLEAR_STATUS = {
    'state': 'idle',
    'message': '普通邮箱本地缓存清理空闲',
}


def set_normal_mail_retention_clear_status(state: str, message: str):
    with NORMAL_MAIL_RETENTION_CLEAR_STATUS_LOCK:
        NORMAL_MAIL_RETENTION_CLEAR_STATUS.update({
            'state': state,
            'message': message,
        })
        return dict(NORMAL_MAIL_RETENTION_CLEAR_STATUS)


def get_normal_mail_retention_clear_status():
    with NORMAL_MAIL_RETENTION_CLEAR_STATUS_LOCK:
        return dict(NORMAL_MAIL_RETENTION_CLEAR_STATUS)


def is_sqlite_database_locked_error(exc: Exception) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and 'database is locked' in str(exc).lower()


def clear_retained_normal_mail_cache_rows() -> int:
    db = get_db()
    last_error = None
    for attempt in range(NORMAL_MAIL_RETENTION_CLEAR_RETRY_ATTEMPTS):
        try:
            cursor = db.execute('DELETE FROM retained_normal_mail_messages')
            db.commit()
            return int(cursor.rowcount if cursor.rowcount is not None else 0)
        except sqlite3.OperationalError as exc:
            db.rollback()
            if not is_sqlite_database_locked_error(exc):
                raise
            last_error = exc
            if attempt + 1 >= NORMAL_MAIL_RETENTION_CLEAR_RETRY_ATTEMPTS:
                break
            time.sleep(NORMAL_MAIL_RETENTION_CLEAR_RETRY_DELAY_SECONDS * (attempt + 1))
    raise last_error or sqlite3.OperationalError('database is locked')


def run_normal_mail_retention_clear_operation():
    with app.app_context():
        try:
            deleted_count = clear_retained_normal_mail_cache_rows()
        except Exception as exc:
            set_normal_mail_retention_clear_status('failed', f'清理失败：{exc}')
            return
        set_normal_mail_retention_clear_status(
            'succeeded',
            f'已清理 {deleted_count} 封普通邮箱本地缓存邮件',
        )


def start_normal_mail_retention_clear_operation():
    worker = threading.Thread(
        target=run_normal_mail_retention_clear_operation,
        name='normal-mail-retention-clear',
        daemon=True,
    )
    with NORMAL_MAIL_RETENTION_CLEAR_STATUS_LOCK:
        if NORMAL_MAIL_RETENTION_CLEAR_STATUS.get('state') == 'running':
            status = dict(NORMAL_MAIL_RETENTION_CLEAR_STATUS)
            status['already_running'] = True
            return status
        NORMAL_MAIL_RETENTION_CLEAR_STATUS.update({
            'state': 'running',
            'message': '正在清理普通邮箱本地缓存…',
        })
        worker.start()
        status = dict(NORMAL_MAIL_RETENTION_CLEAR_STATUS)
        status['already_running'] = False
    return status


def get_normal_mail_retention_db_file_bytes() -> int:
    if not DATABASE or not os.path.exists(DATABASE):
        return 0
    return max(0, int(os.path.getsize(DATABASE)))


NORMAL_MAIL_RETENTION_SIZE_SQL_TERMS = tuple(
    "length(CAST(coalesce(" + column + ", '') AS BLOB))"
    for column in NORMAL_MAIL_RETENTION_TEXT_COLUMNS
)
NORMAL_MAIL_RETENTION_SIZE_SQL = ' + '.join(NORMAL_MAIL_RETENTION_SIZE_SQL_TERMS)


def get_normal_mail_retention_size_sql() -> str:
    return NORMAL_MAIL_RETENTION_SIZE_SQL


def get_normal_mail_retention_storage_stats():
    db = get_db()
    size_sql = get_normal_mail_retention_size_sql()
    def query_retention_stats():
        return db.execute(
            f'''
            SELECT
                COUNT(*) AS saved_message_count,
                COALESCE(SUM(CASE WHEN body_cached = 1 THEN 1 ELSE 0 END), 0)
                    AS cached_body_count,
                COALESCE(SUM({size_sql}), 0) AS estimated_retained_bytes
            FROM retained_normal_mail_messages
            '''
        ).fetchone()

    row = query_retention_stats()
    clear_status = get_normal_mail_retention_clear_status()
    if clear_status.get('state') == 'succeeded':
        row = query_retention_stats()

    enabled_value = normalize_bool_setting_value(
        get_setting('normal_mail_local_retention_enabled', 'false')
    )
    return {
        'enabled': enabled_value == 'true',
        'saved_message_count': int(row['saved_message_count'] or 0),
        'cached_body_count': int(row['cached_body_count'] or 0),
        'estimated_retained_bytes': int(row['estimated_retained_bytes'] or 0),
        'db_file_bytes': get_normal_mail_retention_db_file_bytes(),
        'clear_status': clear_status,
    }


@app.route('/api/settings/normal-mail-retention/status', methods=['GET'])
@login_required
def api_get_normal_mail_retention_status():
    """返回普通邮箱本地保留统计，供设置页展示。"""
    return jsonify({
        'success': True,
        'status': get_normal_mail_retention_storage_stats(),
    })


@app.route('/api/settings/normal-mail-retention/clear', methods=['POST'])
@login_required
def api_clear_normal_mail_retention_cache():
    """显式启动普通邮箱本地保留缓存清理。"""
    status = start_normal_mail_retention_clear_operation()
    return jsonify({
        'success': True,
        'status': status,
        'already_running': bool(status.get('already_running', False)),
    })


@app.route('/api/settings/validate-cron', methods=['POST'])
@login_required
def api_validate_cron():
    """验证 Cron 表达式"""
    try:
        from croniter import croniter  # noqa: F401
    except ImportError:
        return jsonify({'success': False, 'error': 'croniter 库未安装，请运行: pip install croniter'})

    data = request.json or {}
    cron_expr = data.get('cron_expression', '').strip()
    requested_timezone = str(data.get('time_zone', '')).strip()
    expected_fields = data.get('expected_fields')

    if not cron_expr:
        return jsonify({'success': False, 'error': 'Cron 表达式不能为空'})

    if expected_fields is not None:
        try:
            expected_field_count = int(expected_fields)
        except (TypeError, ValueError):
            expected_field_count = 0
        if expected_field_count > 0 and len(cron_expr.split()) != expected_field_count:
            return jsonify({
                'success': False,
                'valid': False,
                'error': f'仅支持 {expected_field_count} 段 Cron'
            })

    if requested_timezone and not is_valid_app_timezone_name(requested_timezone):
        return jsonify({'success': False, 'error': 'Invalid time zone'})

    preview_timezone = normalize_app_timezone_name(requested_timezone, get_app_timezone())

    try:
        preview = build_cron_preview(cron_expr, preview_timezone)
        return jsonify({
            'success': True,
            'valid': True,
            'next_run': preview['next_run'],
            'future_runs': preview['future_runs'],
            'time_zone': preview['time_zone']
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'valid': False,
            'error': f'Cron 表达式无效: {str(e)}'
        })


@app.route('/api/settings', methods=['GET'])
@login_required
def api_get_settings():
    """获取所有设置"""
    settings = get_all_settings()
    # 隐藏密码的部分字符，不返回原始 bcrypt 哈希
    if 'login_password' in settings:
        pwd = settings.pop('login_password')
        if len(pwd) > 2:
            settings['login_password_masked'] = pwd[0] + '*' * (len(pwd) - 2) + pwd[-1]
        else:
            settings['login_password_masked'] = '*' * len(pwd)
    # 返回解密后的对外 API Key
    settings['external_api_key'] = get_external_api_key()
    settings['cloudflare_worker_domain'] = get_cloudflare_worker_domain()
    settings['cloudflare_email_domains'] = ', '.join(get_cloudflare_email_domains())
    settings['cloudflare_admin_password'] = get_cloudflare_admin_password()
    settings.pop('cloudflare_ai_username_api_key', None)
    cloudflare_ai_api_key = get_setting_decrypted('cloudflare_ai_username_api_key', '')
    settings['cloudflare_ai_username_enabled'] = get_setting('cloudflare_ai_username_enabled', 'false')
    settings['cloudflare_ai_username_api_url'] = get_setting('cloudflare_ai_username_api_url', '')
    settings['cloudflare_ai_username_model'] = get_setting('cloudflare_ai_username_model', '')
    settings['cloudflare_ai_username_prompt'] = get_setting(
        'cloudflare_ai_username_prompt',
        CLOUDFLARE_AI_USERNAME_DEFAULT_PROMPT,
    )
    settings['cloudflare_ai_username_api_key_configured'] = bool(cloudflare_ai_api_key)
    settings['cloudflare_ai_username_api_key_masked'] = '********' if cloudflare_ai_api_key else ''
    settings['app_timezone'] = get_app_timezone()
    settings['show_account_created_at'] = get_setting('show_account_created_at', 'true')
    settings['show_account_sort_order'] = get_setting('show_account_sort_order', 'false')
    settings['show_group_id'] = get_setting('show_group_id', 'true')
    settings['normal_mail_local_retention_enabled'] = get_setting(
        'normal_mail_local_retention_enabled',
        'false',
    )
    settings['refresh_concurrency'] = get_setting('refresh_concurrency', str(TOKEN_REFRESH_CONCURRENCY_DEFAULT))
    settings['verify_concurrency'] = get_setting('verify_concurrency', str(VERIFY_CONCURRENCY_DEFAULT))
    settings['refresh_skip_recent_days'] = get_setting('refresh_skip_recent_days', '0')
    return jsonify({'success': True, 'settings': settings})


@app.route('/api/settings', methods=['PUT'])
@login_required
def api_update_settings():
    """更新设置"""
    data = request.json or {}
    updated = []
    errors = []

    # 更新登录密码：必须验证当前密码；含速率限制与 bcrypt 字节上限校验；成功后轮换会话版本
    if 'login_password' in data:
        new_password = str(data.get('login_password') or '').strip()
        if new_password:
            client_ip = request.remote_addr
            allowed, remaining_time = check_rate_limit(client_ip)
            if not allowed:
                return jsonify({
                    'success': False,
                    'error': f'密码验证失败次数过多，请在 {remaining_time} 秒后重试'
                }), 429
            if len(new_password) < 8:
                return jsonify({'success': False, 'error': '密码长度至少为 8 位'})
            byte_length_error = validate_password_byte_length(new_password)
            if byte_length_error:
                return jsonify({'success': False, 'error': byte_length_error})
            current_password = str(data.get('current_login_password') or '')
            if not current_password:
                return jsonify({'success': False, 'error': '修改登录密码需要验证当前密码'})
            if not verify_login_password(current_password):
                record_login_failure(client_ip)
                return jsonify({'success': False, 'error': '当前登录密码错误'})
            reset_login_attempts(client_ip)
            hashed_password = hash_password(new_password)
            if not set_setting('login_password', hashed_password):
                return jsonify({'success': False, 'error': '更新登录密码失败'})
            new_session_version = rotate_login_session_version()
            # 当前改密会话继续有效，其余旧会话在下次请求时失效
            session['logged_in'] = True
            session.permanent = True
            bind_login_session_version(new_session_version)
            updated.append('登录密码')

    # 更新刷新周期
    if 'refresh_interval_days' in data:
        try:
            days = int(data['refresh_interval_days'])
            if days < 1 or days > 90:
                errors.append('刷新周期必须在 1-90 天之间')
            elif set_setting('refresh_interval_days', str(days)):
                updated.append('刷新周期')
            else:
                errors.append('更新刷新周期失败')
        except ValueError:
            errors.append('刷新周期必须是数字')

    # 更新刷新间隔
    if 'refresh_delay_seconds' in data:
        try:
            seconds = int(data['refresh_delay_seconds'])
            if seconds < 0 or seconds > 60:
                errors.append('刷新间隔必须在 0-60 秒之间')
            elif set_setting('refresh_delay_seconds', str(seconds)):
                updated.append('刷新间隔')
            else:
                errors.append('更新刷新间隔失败')
        except ValueError:
            errors.append('刷新间隔必须是数字')

    # 更新刷新并发数
    if 'refresh_concurrency' in data:
        try:
            concurrency = int(data['refresh_concurrency'])
            if concurrency < 1 or concurrency > TOKEN_REFRESH_CONCURRENCY_MAX:
                errors.append(f'刷新并发数必须在 1-{TOKEN_REFRESH_CONCURRENCY_MAX} 之间')
            elif set_setting('refresh_concurrency', str(concurrency)):
                updated.append('刷新并发数')
            else:
                errors.append('更新刷新并发数失败')
        except ValueError:
            errors.append('刷新并发数必须是数字')

    # 更新验活并发数
    if 'verify_concurrency' in data:
        try:
            verify_concurrency = int(data['verify_concurrency'])
            if verify_concurrency < 1 or verify_concurrency > VERIFY_CONCURRENCY_MAX:
                errors.append(f'验活并发数必须在 1-{VERIFY_CONCURRENCY_MAX} 之间')
            elif set_setting('verify_concurrency', str(verify_concurrency)):
                updated.append('验活并发数')
            else:
                errors.append('更新验活并发数失败')
        except ValueError:
            errors.append('验活并发数必须是数字')

    # 更新跳过近期已刷新天数
    if 'refresh_skip_recent_days' in data:
        try:
            skip_days = int(data['refresh_skip_recent_days'])
            if skip_days < 0 or skip_days > 90:
                errors.append('跳过近期已刷新天数必须在 0-90 天之间')
            elif set_setting('refresh_skip_recent_days', str(skip_days)):
                updated.append('跳过近期已刷新天数')
            else:
                errors.append('更新跳过近期已刷新天数失败')
        except ValueError:
            errors.append('跳过近期已刷新天数必须是数字')

    # 更新 Cron 表达式
    if 'refresh_cron' in data:
        cron_expr = data['refresh_cron'].strip()
        if cron_expr:
            try:
                from croniter import croniter
                from datetime import datetime
                croniter(cron_expr, datetime.now())
                if set_setting('refresh_cron', cron_expr):
                    updated.append('Cron 表达式')
                else:
                    errors.append('更新 Cron 表达式失败')
            except ImportError:
                errors.append('croniter 库未安装')
            except Exception as e:
                errors.append(f'Cron 表达式无效: {str(e)}')

    # 更新刷新策略
    if 'use_cron_schedule' in data:
        use_cron = str(data['use_cron_schedule']).lower()
        if use_cron in ('true', 'false'):
            if set_setting('use_cron_schedule', use_cron):
                updated.append('刷新策略')
            else:
                errors.append('更新刷新策略失败')
        else:
            errors.append('刷新策略必须是 true 或 false')

    # 更新定时刷新开关
    if 'enable_scheduled_refresh' in data:
        enable = str(data['enable_scheduled_refresh']).lower()
        if enable in ('true', 'false'):
            if set_setting('enable_scheduled_refresh', enable):
                updated.append('定时刷新开关')
            else:
                errors.append('更新定时刷新开关失败')
        else:
            errors.append('定时刷新开关必须是 true 或 false')

    if 'app_timezone' in data:
        app_timezone = str(data['app_timezone']).strip()
        if not is_valid_app_timezone_name(app_timezone):
            errors.append('Invalid time zone')
        elif set_setting('app_timezone', app_timezone):
            updated.append('Time zone')
        else:
            errors.append('Failed to save time zone')

    if 'show_account_created_at' in data:
        show_created_at = str(data['show_account_created_at']).lower()
        if show_created_at in ('true', 'false'):
            if set_setting('show_account_created_at', show_created_at):
                updated.append('创建时间展示')
            else:
                errors.append('更新创建时间展示失败')
        else:
            errors.append('创建时间展示必须是 true 或 false')

    if 'show_account_sort_order' in data:
        show_sort_order = str(data['show_account_sort_order']).lower()
        if show_sort_order in ('true', 'false'):
            if set_setting('show_account_sort_order', show_sort_order):
                updated.append('排序值展示')
            else:
                errors.append('更新排序值展示失败')
        else:
            errors.append('排序值展示必须是 true 或 false')

    if 'show_group_id' in data:
        show_group_id = str(data['show_group_id']).lower()
        if show_group_id in ('true', 'false'):
            if set_setting('show_group_id', show_group_id):
                updated.append('组ID展示')
            else:
                errors.append('更新组ID展示失败')
        else:
            errors.append('组ID展示必须是 true 或 false')

    if 'normal_mail_local_retention_enabled' in data:
        retention_enabled = str(data['normal_mail_local_retention_enabled']).strip().lower()
        if retention_enabled in ('true', 'false'):
            normalized_retention_enabled = normalize_bool_setting_value(retention_enabled)
            if set_setting(
                'normal_mail_local_retention_enabled',
                normalized_retention_enabled,
            ):
                set_normal_mail_local_retention_enabled_cache(normalized_retention_enabled)
                updated.append('普通邮箱本地保留开关')
            else:
                errors.append('更新普通邮箱本地保留开关失败')
        else:
            errors.append('普通邮箱本地保留开关必须是 true 或 false')

    # 更新对外 API Key
    if 'external_api_key' in data:
        new_ext_key = str(data['external_api_key'] or '').strip()
        if new_ext_key:
            if len(new_ext_key) < 12:
                errors.append('对外 API Key 长度至少为 12 位')
            elif set_setting_encrypted('external_api_key', new_ext_key):
                updated.append('对外 API Key')
            else:
                errors.append('更新对外 API Key 失败')
        else:
            if set_setting_encrypted('external_api_key', ''):
                updated.append('对外 API Key（已清空）')

    if 'cloudflare_worker_domain' in data:
        new_domain = data['cloudflare_worker_domain'].strip()
        if set_setting('cloudflare_worker_domain', new_domain):
            updated.append('Cloudflare Worker 域名')
        else:
            errors.append('更新 Cloudflare Worker 域名失败')

    if 'cloudflare_email_domains' in data:
        new_domains = data['cloudflare_email_domains'].strip()
        if set_setting('cloudflare_email_domains', new_domains):
            updated.append('Cloudflare 邮箱域名')
        else:
            errors.append('更新 Cloudflare 邮箱域名失败')

    if 'cloudflare_admin_password' in data:
        new_password = str(data['cloudflare_admin_password'] or '').strip()
        if set_setting_encrypted('cloudflare_admin_password', new_password):
            updated.append('Cloudflare 管理密码')
        else:
            errors.append('更新 Cloudflare 管理密码失败')

    if 'cloudflare_ai_username_enabled' in data:
        enabled = normalize_bool_setting_value(data['cloudflare_ai_username_enabled'])
        if set_setting('cloudflare_ai_username_enabled', enabled):
            updated.append('Cloudflare AI 用户名开关')
        else:
            errors.append('保存 Cloudflare AI 用户名开关失败')

    if 'cloudflare_ai_username_api_url' in data:
        if set_setting('cloudflare_ai_username_api_url', str(data['cloudflare_ai_username_api_url']).strip()):
            updated.append('Cloudflare AI API 地址')
        else:
            errors.append('保存 Cloudflare AI API 地址失败')

    if 'cloudflare_ai_username_model' in data:
        if set_setting('cloudflare_ai_username_model', str(data['cloudflare_ai_username_model']).strip()):
            updated.append('Cloudflare AI 模型')
        else:
            errors.append('保存 Cloudflare AI 模型失败')

    if 'cloudflare_ai_username_prompt' in data:
        prompt = str(data['cloudflare_ai_username_prompt'] or '').strip() or CLOUDFLARE_AI_USERNAME_DEFAULT_PROMPT
        if set_setting('cloudflare_ai_username_prompt', prompt):
            updated.append('Cloudflare AI 提示词')
        else:
            errors.append('保存 Cloudflare AI 提示词失败')

    if data.get('cloudflare_ai_username_clear_api_key'):
        if set_setting_encrypted('cloudflare_ai_username_api_key', ''):
            updated.append('Cloudflare AI API Key（已清空）')
        else:
            errors.append('清空 Cloudflare AI API Key 失败')
    elif 'cloudflare_ai_username_api_key' in data:
        ai_api_key = str(data['cloudflare_ai_username_api_key'] or '').strip()
        if ai_api_key:
            if set_setting_encrypted('cloudflare_ai_username_api_key', ai_api_key):
                updated.append('Cloudflare AI API Key')
            else:
                errors.append('保存 Cloudflare AI API Key 失败')

    if errors:
        return jsonify({'success': False, 'error': '；'.join(errors)})

    if updated:
        scheduler_setting_keys = {
            'refresh_interval_days',
            'refresh_cron',
            'use_cron_schedule',
            'enable_scheduled_refresh',
            'app_timezone',
        }
        if any(key in data for key in scheduler_setting_keys):
            reloader = globals().get('reload_scheduler')
            if callable(reloader):
                reloader()
        return jsonify({'success': True, 'message': f'已更新：{", ".join(updated)}'})
    else:
        return jsonify({'success': False, 'error': '没有需要更新的设置'})


# ==================== 对外 API ====================

@app.route('/api/external/emails', methods=['GET'])
@csrf_exempt
@api_key_required
def api_external_get_emails():
    """对外 API：通过 API Key 获取邮件列表"""
    email_addr = get_query_arg_preserve_plus('email', '').strip()
    folder = request.args.get('folder', 'inbox').strip().lower()
    skip = parse_non_negative_int(request.args.get('skip', 0), 0)
    top = parse_non_negative_int(request.args.get('top', 30), 30, 30)

    if not email_addr:
        return jsonify({'success': False, 'error': '缺少 email 参数'}), 400

    # 验证 folder 参数
    valid_folders = ['inbox', 'junkemail']
    if folder not in valid_folders:
        return jsonify({'success': False, 'error': f'folder 参数无效，支持: {", ".join(valid_folders)}'}), 400

    account = resolve_account_for_email_api(email_addr)
    if not account:
        return jsonify({'success': False, 'error': '邮箱账号不存在'}), 404

    # 获取代理设置：账号级配置优先，未配置时继承分组代理
    proxy_url = get_account_proxy_url(account)
    fallback_proxy_urls = get_account_proxy_failover_urls(account)

    # 收集所有错误信息
    all_errors = {}

    # 1. 尝试 Graph API
    graph_result = get_emails_graph(
        account['client_id'],
        account['refresh_token'],
        folder,
        skip,
        top,
        proxy_url,
        fallback_proxy_urls,
    )
    if graph_result.get('success'):
        emails = graph_result.get('emails', [])
        formatted = [format_graph_email_item(e, folder) for e in emails]
        return jsonify({
            'success': True,
            'emails': formatted,
            'method': 'Graph API',
            'has_more': len(formatted) >= top
        })
    else:
        graph_error = graph_result.get('error')
        all_errors['graph'] = graph_error
        if isinstance(graph_error, dict) and graph_error.get('type') in ('ProxyError', 'ConnectionError'):
            return jsonify({'success': False, 'error': '账号代理或分组代理连接失败', 'details': all_errors})

    # 2. 尝试新版 IMAP
    imap_new_result = get_emails_imap_with_server(
        account['email'], account['client_id'], account['refresh_token'],
        folder, skip, top, IMAP_SERVER_NEW, proxy_url, fallback_proxy_urls
    )
    if imap_new_result.get('success'):
        return jsonify({
            'success': True,
            'emails': imap_new_result.get('emails', []),
            'method': 'IMAP (New)',
            'has_more': False
        })
    else:
        all_errors['imap_new'] = imap_new_result.get('error')

    # 3. 尝试旧版 IMAP
    imap_old_result = get_emails_imap_with_server(
        account['email'], account['client_id'], account['refresh_token'],
        folder, skip, top, IMAP_SERVER_OLD, proxy_url, fallback_proxy_urls
    )
    if imap_old_result.get('success'):
        return jsonify({
            'success': True,
            'emails': imap_old_result.get('emails', []),
            'method': 'IMAP (Old)',
            'has_more': False
        })
    else:
        all_errors['imap_old'] = imap_old_result.get('error')

    return jsonify({'success': False, 'error': '无法获取邮件，所有方式均失败', 'details': all_errors})
