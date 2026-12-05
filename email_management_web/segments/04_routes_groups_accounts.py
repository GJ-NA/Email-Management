from __future__ import annotations

from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    # These segmented files are executed into the shared `email_management`
    # globals at runtime. Importing from the assembled module keeps IDE
    # inspections from flagging the shared names as unresolved.
    from email_management import *  # noqa: F403


@app.route('/login', methods=['GET', 'POST'])
@csrf_exempt  # 登录接口排除CSRF保护（用户未登录时无法获取token）
def login():
    """登录页面"""
    if request.method == 'POST':
        try:
            # 获取客户端 IP
            client_ip = request.remote_addr

            # 检查速率限制
            allowed, remaining_time = check_rate_limit(client_ip)
            if not allowed:
                return jsonify({
                    'success': False,
                    'error': f'登录失败次数过多，请在 {remaining_time} 秒后重试'
                }), 429

            data = request.get_json(silent=True) if request.is_json else request.form
            data = data or {}
            password = data.get('password', '')
            duration_provided = 'session_duration_days' in data
            duration_days = normalize_login_session_duration(
                data.get('session_duration_days'),
                allow_default=not duration_provided,
            )

            # 从数据库获取密码哈希
            stored_password = get_login_password()

            # 验证密码
            if verify_password(password, stored_password):
                if duration_days is None:
                    return jsonify({'success': False, 'error': '登录有效期无效'}), 400
                # 登录成功，重置失败记录
                reset_login_attempts(client_ip)
                establish_web_login_session(duration_days)
                return jsonify({'success': True, 'message': '登录成功'})
            else:
                # 登录失败，记录失败次数
                record_login_failure(client_ip)
                return jsonify({'success': False, 'error': '密码错误'})
        except Exception as e:
            app.logger.exception('Login error: %s', sanitize_error_details(str(e)))
            return jsonify({'success': False, 'error': '登录处理失败，请稍后重试'}), 500

    # GET 请求返回登录页面
    return render_template('login.html')


@app.route('/logout', methods=['POST'])
def logout():
    """退出登录（仅支持 POST + CSRF，防止跨站登出攻击）"""
    clear_web_login_session()
    if request.is_json or 'application/json' in str(request.headers.get('Accept') or ''):
        return jsonify({'success': True, 'message': '已退出登录'})
    return redirect(url_for('login'))


extension_login_tokens = {}
extension_login_tokens_lock = threading.Lock()
EXTENSION_LOGIN_TOKEN_TTL_SECONDS = 60
EXTENSION_LOGIN_MAX_ACTIVE_TOKENS = 2000


def prune_extension_login_tokens():
    now = time.time()
    expired_tokens = [
        token for token, payload in list(extension_login_tokens.items())
        if float(payload.get('expires_at', 0)) <= now
    ]
    for token in expired_tokens:
        extension_login_tokens.pop(token, None)


def normalize_extension_next_path(next_path: str) -> str:
    value = str(next_path or '').strip()
    if not value or '\\' in value:
        return '/'
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return '/'
    try:
        parsed = urlparse(value)
    except ValueError:
        return '/'
    if parsed.scheme or parsed.netloc:
        return '/'
    if not parsed.path.startswith('/') or parsed.path.startswith('//'):
        return '/'
    normalized = parsed.path
    if parsed.query:
        normalized += f'?{parsed.query}'
    if parsed.fragment:
        normalized += f'#{parsed.fragment}'
    return normalized


@app.route('/api/extension/login', methods=['POST'])
@csrf_exempt
def api_extension_login():
    """浏览器扩展密码登录：返回一次性 Web 会话跳转地址。"""
    client_ip = request.remote_addr

    allowed, remaining_time = check_rate_limit(client_ip)
    if not allowed:
        return jsonify({
            'success': False,
            'error': f'登录失败次数过多，请在 {remaining_time} 秒后重试'
        }), 429

    data = request.get_json(silent=True) or {}
    password = str(data.get('password') or '')
    if not verify_login_password(password):
        record_login_failure(client_ip)
        return jsonify({'success': False, 'error': '密码错误'}), 401

    reset_login_attempts(client_ip)

    token = secrets.token_urlsafe(32)
    next_path = normalize_extension_next_path(data.get('next') or '/')
    with extension_login_tokens_lock:
        prune_extension_login_tokens()
        if len(extension_login_tokens) >= EXTENSION_LOGIN_MAX_ACTIVE_TOKENS:
            oldest_token = min(
                extension_login_tokens,
                key=lambda k: float(extension_login_tokens[k].get('expires_at', 0)),
            )
            extension_login_tokens.pop(oldest_token, None)
        extension_login_tokens[token] = {
            'expires_at': time.time() + EXTENSION_LOGIN_TOKEN_TTL_SECONDS,
            'next': next_path,
            'login_session_version': get_login_session_version(),
        }

    return jsonify({
        'success': True,
        'launch_url': url_for('extension_login', token=token),
        'expires_in': EXTENSION_LOGIN_TOKEN_TTL_SECONDS,
    })


@app.route('/extension-login/<token>', methods=['GET'])
@csrf_exempt
def extension_login(token):
    """消费扩展一次性登录票据，在服务端域名下建立 Web Session。"""
    with extension_login_tokens_lock:
        prune_extension_login_tokens()
        payload = extension_login_tokens.pop(str(token or ''), None)
    if not payload:
        return redirect(url_for('login'))

    token_version = str(payload.get('login_session_version') or DEFAULT_LOGIN_SESSION_VERSION)
    if token_version != get_login_session_version():
        return redirect(url_for('login'))

    establish_web_login_session()
    return redirect(normalize_extension_next_path(payload.get('next') or '/'))


@app.route('/favicon.ico')
def favicon():
    """返回内联极昼冰晶棱镜 SVG favicon"""
    svg = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
        <defs>
            <linearGradient id="fTile" x1="6" y1="4" x2="58" y2="60" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#FFFFFF"/>
                <stop offset="55%" stop-color="#EBF7FF"/>
                <stop offset="100%" stop-color="#D2ECFF"/>
            </linearGradient>
            <linearGradient id="fVault" x1="32" y1="20" x2="32" y2="42" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#0369A1"/>
                <stop offset="100%" stop-color="#082F49"/>
            </linearGradient>
            <linearGradient id="fWingL" x1="10" y1="22" x2="36" y2="52" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#7DD3FC"/>
                <stop offset="50%" stop-color="#38BDF8"/>
                <stop offset="100%" stop-color="#0284C7"/>
            </linearGradient>
            <linearGradient id="fWingR" x1="54" y1="22" x2="28" y2="52" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#93C5FD"/>
                <stop offset="50%" stop-color="#38BDF8"/>
                <stop offset="100%" stop-color="#0369A1"/>
            </linearGradient>
            <linearGradient id="fFlap" x1="32" y1="33" x2="32" y2="52" gradientUnits="userSpaceOnUse">
                <stop offset="0%" stop-color="#E0F2FE"/>
                <stop offset="45%" stop-color="#7DD3FC"/>
                <stop offset="100%" stop-color="#0EA5E9"/>
            </linearGradient>
            <linearGradient id="fSeal" x1="0" y1="0" x2="1" y2="1">
                <stop offset="0%" stop-color="#FED7AA"/>
                <stop offset="35%" stop-color="#FB923C"/>
                <stop offset="100%" stop-color="#EA580C"/>
            </linearGradient>
            <clipPath id="fEnv">
                <rect x="9" y="21" width="46" height="31" rx="7"/>
            </clipPath>
        </defs>
        <rect x="2.5" y="2.5" width="59" height="59" rx="15.5" fill="url(#fTile)"/>
        <rect x="3.25" y="3.25" width="57.5" height="57.5" rx="14.75" stroke="#38BDF8" stroke-opacity="0.72" stroke-width="1.5"/>
        <rect x="4.75" y="4.75" width="54.5" height="54.5" rx="13.25" stroke="#FFFFFF" stroke-width="1.5"/>
        <rect x="9" y="21" width="46" height="31" rx="7" fill="url(#fVault)"/>
        <rect x="15" y="12" width="34" height="25" rx="5.5" fill="#FFFFFF"/>
        <rect x="19" y="16.8" width="10" height="3.4" rx="1.7" fill="#FB923C"/>
        <rect x="31" y="16.8" width="14" height="3.4" rx="1.7" fill="#38BDF8" fill-opacity="0.75"/>
        <g clip-path="url(#fEnv)">
            <path d="M9 22 L35 39 L9 52 Z" fill="url(#fWingL)"/>
            <path d="M55 22 L29 39 L55 52 Z" fill="url(#fWingR)"/>
            <path d="M9 52 L28 36 Q32 33 36 36 L55 52 Z" fill="url(#fFlap)"/>
            <path d="M10 22.5 L32 37 L54 22.5" stroke="#FFFFFF" stroke-width="1.6" stroke-linejoin="round"/>
            <path d="M11 51.2 L28.5 36.5 Q32 33.8 35.5 36.5 L53 51.2" stroke="#FFFFFF" stroke-width="1.5" stroke-linecap="round"/>
        </g>
        <g transform="translate(32 36) rotate(45)">
            <rect x="-6.4" y="-6.4" width="12.8" height="12.8" rx="3.5" fill="url(#fSeal)" stroke="#FFFFFF" stroke-width="1.4"/>
        </g>
    </svg>'''
    response = make_response(svg)
    response.headers['Content-Type'] = 'image/svg+xml'
    response.headers['Cache-Control'] = 'public, max-age=31536000'
    return response


_index_css_bundle_cache: Dict[tuple, tuple[str, str]] = {}


@app.route('/assets/index.css')
def bundled_index_css():
    """返回合并后的首页样式，避免代理层拦截 CSS @import 子请求。"""
    static_root = Path(app.static_folder)
    sig = []
    for filename in INDEX_CSS_FILES:
        try:
            st = (static_root / filename).stat()
            sig.append((filename, st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((filename, 0, 0))
    cache_key = tuple(sig)
    cached = _index_css_bundle_cache.get(cache_key)
    if cached:
        combined_css, etag_hash = cached
    else:
        combined_css = '\n\n'.join(
            (static_root / filename).read_text(encoding='utf-8')
            for filename in INDEX_CSS_FILES
        )
        etag_hash = compute_static_assets_hash(INDEX_CSS_FILES)
        if len(_index_css_bundle_cache) > 8:
            _index_css_bundle_cache.clear()
        _index_css_bundle_cache[cache_key] = (combined_css, etag_hash)

    response = Response(combined_css, mimetype='text/css')
    response.headers['ETag'] = f'"index-{etag_hash}"'
    if request.args.get('v'):
        response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
    else:
        response.headers['Cache-Control'] = 'no-cache, max-age=0'
    return response


@app.route('/')
@login_required
def index():
    """主页"""
    response = make_response(render_template(
        'index.html',
        app_version=APP_VERSION,
        repository_url=REPOSITORY_URL,
        frontend_asset_hash=get_frontend_asset_hash(),
    ))
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    response.vary.add('Cookie')
    return response


@app.route('/api/csrf-token', methods=['GET'])
@login_required
@csrf_exempt  # CSRF token获取接口排除CSRF保护
def get_csrf_token():
    """获取CSRF Token"""
    response = None
    if CSRF_AVAILABLE:
        token = generate_csrf()
        response = jsonify({'csrf_token': token, 'csrf_disabled': False})
    else:
        response = jsonify({'csrf_token': None, 'csrf_disabled': True})

    # CSRF token 必须与当前登录 session 一致，禁止浏览器或代理缓存。
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    response.vary.add('Cookie')
    return response


# ==================== 分组 API ====================

@app.route('/api/groups', methods=['GET'])
@login_required
def api_get_groups():
    """获取所有分组"""
    groups = load_groups()
    # 添加每个分组的邮箱数量
    for group in groups:
        if group['name'] == '临时邮箱':
            # 临时邮箱分组从 temp_emails 表获取数量
            group['account_count'] = get_temp_email_count()
            group['descendant_account_count'] = group['account_count']
            group['sort_position'] = None
        else:
            group['account_count'] = get_group_account_count(group['id'])
            if 'descendant_account_count' not in group:
                group['descendant_account_count'] = get_group_account_count(group['id'], recursive=True)
            group['sort_position'] = get_group_sort_position(group['id'])
    return jsonify({'success': True, 'groups': groups})


@app.route('/api/groups/<int:group_id>', methods=['GET'])
@login_required
def api_get_group(group_id):
    """获取单个分组"""
    group = get_group_by_id(group_id)
    if not group:
        return jsonify({'success': False, 'error': '分组不存在'})
    group['account_count'] = get_group_account_count(group_id)
    group['descendant_account_count'] = get_group_account_count(group_id, recursive=True)
    group['sort_position'] = get_group_sort_position(group_id)
    return jsonify({'success': True, 'group': group})


@app.route('/api/groups', methods=['POST'])
@login_required
def api_add_group():
    """添加分组"""
    data = request.json
    name = sanitize_input(data.get('name', '').strip(), max_length=100)
    description = sanitize_input(data.get('description', ''), max_length=500)
    color = normalize_hex_color(data.get('color'), '#1a1a1a')
    proxy_url = data.get('proxy_url', '').strip()
    fallback_proxy_url_1 = data.get('fallback_proxy_url_1', '').strip()
    fallback_proxy_url_2 = data.get('fallback_proxy_url_2', '').strip()
    sort_position_raw = data.get('sort_position')
    parent_id_raw = data.get('parent_id')

    if not name:
        return jsonify({'success': False, 'error': '分组名称不能为空'})

    try:
        sort_position = int(sort_position_raw) if sort_position_raw not in (None, '') else None
        parent_id = normalize_group_parent_id(parent_id_raw)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '分组参数无效'})

    valid_parent, parent_error, _ = validate_group_parent_for_create(parent_id)
    if not valid_parent:
        return jsonify({'success': False, 'error': parent_error})

    try:
        for label, p_url in (
            ('主代理地址', proxy_url),
            ('备用代理 1', fallback_proxy_url_1),
            ('备用代理 2', fallback_proxy_url_2),
        ):
            if p_url:
                validate_proxy_url_outbound(p_url, label)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    group_id = add_group(name, description, color, proxy_url, fallback_proxy_url_1, fallback_proxy_url_2, sort_position, parent_id)
    if group_id:
        return jsonify({'success': True, 'message': '分组创建成功', 'group_id': group_id})
    else:
        return jsonify({'success': False, 'error': '分组名称已存在'})


@app.route('/api/groups/<int:group_id>', methods=['PUT'])
@login_required
def api_update_group(group_id):
    """更新分组"""
    data = request.json
    name = sanitize_input(data.get('name', '').strip(), max_length=100)
    description = sanitize_input(data.get('description', ''), max_length=500)
    color = normalize_hex_color(data.get('color'), '#1a1a1a')
    proxy_url = data.get('proxy_url', '').strip()
    fallback_proxy_url_1 = data.get('fallback_proxy_url_1', '').strip()
    fallback_proxy_url_2 = data.get('fallback_proxy_url_2', '').strip()
    sort_position_raw = data.get('sort_position')
    parent_id_provided = 'parent_id' in data
    parent_id_raw = data.get('parent_id') if parent_id_provided else None

    if not name:
        return jsonify({'success': False, 'error': '分组名称不能为空'})

    try:
        sort_position = int(sort_position_raw) if sort_position_raw not in (None, '') else None
        parent_id = normalize_group_parent_id(parent_id_raw) if parent_id_provided else None
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': '分组参数无效'})

    try:
        for label, p_url in (
            ('主代理地址', proxy_url),
            ('备用代理 1', fallback_proxy_url_1),
            ('备用代理 2', fallback_proxy_url_2),
        ):
            if p_url:
                validate_proxy_url_outbound(p_url, label)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    if parent_id_provided:
        valid_move, move_error = validate_group_move(group_id, parent_id)
        if not valid_move:
            return jsonify({'success': False, 'error': move_error})
        update_success = update_group(
            group_id, name, description, color, proxy_url,
            fallback_proxy_url_1, fallback_proxy_url_2, sort_position,
            parent_id=parent_id
        )
    else:
        update_success = update_group(group_id, name, description, color, proxy_url, fallback_proxy_url_1, fallback_proxy_url_2, sort_position)

    if update_success:
        return jsonify({'success': True, 'message': '分组更新成功'})
    else:
        return jsonify({'success': False, 'error': '更新失败'})


@app.route('/api/groups/<int:group_id>', methods=['DELETE'])
@login_required
def api_delete_group(group_id):
    """删除分组"""
    if group_id == 1:
        return jsonify({'success': False, 'error': '默认分组不能删除'})

    result = delete_group_tree(group_id)
    if result.get('success'):
        child_count = int(result.get('deleted_child_count') or 0)
        return jsonify({
            'success': True,
            'message': '分组已删除，邮箱已移至默认分组',
            'deleted_child_count': child_count,
        })
    else:
        return jsonify({'success': False, 'error': result.get('error') or '删除失败'})


@app.route('/api/groups/reorder', methods=['PUT'])
@login_required
def api_reorder_groups():
    """重新排序分组"""
    data = request.json or {}
    group_ids = data.get('group_ids', [])
    parent_id_raw = data.get('parent_id')

    if not isinstance(group_ids, list) or not all(isinstance(group_id, int) for group_id in group_ids):
        return jsonify({'success': False, 'error': '分组排序参数无效'})

    try:
        parent_id = normalize_group_parent_id(parent_id_raw)
    except ValueError:
        return jsonify({'success': False, 'error': '父分组无效'})

    if reorder_groups(group_ids, parent_id):
        return jsonify({'success': True, 'message': '分组排序已更新'})
    else:
        return jsonify({'success': False, 'error': '分组排序失败'})


def append_temp_email_export_sections(lines: List[str], temp_emails: List[Dict[str, Any]]) -> int:
    exported_count = 0
    cloudflare_list = [te for te in temp_emails if te.get('provider') == 'cloudflare']

    if cloudflare_list:
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for te in cloudflare_list:
            channel_name = str(te.get('cloudflare_channel_name') or 'default').strip() or 'default'
            grouped.setdefault(channel_name, []).append(te)
        for channel_name in sorted(grouped.keys(), key=str.lower):
            lines.append(f'[cloudflare:{channel_name}]')
            for te in grouped[channel_name]:
                lines.append(te['email'])
                exported_count += 1

    return exported_count


export_verify_tokens_lock = threading.Lock()
EXPORT_VERIFY_MAX_ACTIVE_TOKENS = 2000


def _get_or_init_export_session_id() -> str:
    sid = str(session.get('_export_sid') or '').strip()
    if not sid:
        sid = secrets.token_urlsafe(16)
        session['_export_sid'] = sid
        session.modified = True
    return sid


def _extract_export_verify_token(json_payload: Optional[Dict[str, Any]] = None) -> str:
    token = ''
    if isinstance(json_payload, dict) and json_payload.get('verify_token'):
        token = str(json_payload.get('verify_token') or '').strip()
    if not token:
        token = str(request.headers.get('X-Verify-Token') or '').strip()
    if not token:
        token = str(request.args.get('verify_token') or '').strip()
    return token


def consume_export_verify_token(verify_token: str):
    """线程安全地消费一次性导出验证令牌，校验过期与当前登录会话绑定。"""
    token = str(verify_token or '').strip()
    if not token:
        return False, (jsonify({'success': False, 'error': '需要二次验证', 'need_verify': True}), 401)

    now = time.time()
    with export_verify_tokens_lock:
        token_data = export_verify_tokens.pop(token, None)
        expired_tokens = [k for k, v in list(export_verify_tokens.items()) if float(v.get('expires', 0)) < now]
        for expired_key in expired_tokens:
            export_verify_tokens.pop(expired_key, None)

    if not token_data:
        return False, (jsonify({'success': False, 'error': '需要二次验证', 'need_verify': True}), 401)

    if float(token_data.get('expires', 0)) < now:
        return False, (jsonify({'success': False, 'error': '验证已过期，请重新验证', 'need_verify': True}), 401)

    expected_version = str(token_data.get('login_session_version') or '')
    actual_version = str(session.get('login_session_version') or get_login_session_version())
    if expected_version and expected_version != actual_version:
        return False, (jsonify({'success': False, 'error': '验证令牌与当前会话不匹配，请重新验证', 'need_verify': True}), 401)

    expected_sid = str(token_data.get('session_id') or '')
    actual_sid = str(session.get('_export_sid') or '')
    if expected_sid and expected_sid != actual_sid:
        return False, (jsonify({'success': False, 'error': '验证令牌与当前会话不匹配，请重新验证', 'need_verify': True}), 401)

    return True, None


@app.route('/api/groups/<int:group_id>/export', methods=['GET', 'POST'])
@login_required
def api_export_group(group_id):
    """导出分组下的所有邮箱账号为 TXT 文件（需要二次验证）"""
    data = request.get_json(silent=True) if request.method == 'POST' else None
    verify_token = _extract_export_verify_token(data)
    ok, error_response = consume_export_verify_token(verify_token)
    if not ok:
        return error_response

    group = get_group_by_id(group_id)
    if not group:
        return jsonify({'success': False, 'error': '分组不存在'})

    lines = []
    is_temp_group = group['name'] == '临时邮箱'

    if is_temp_group:
        # 临时邮箱分组从 temp_emails 表获取数据
        temp_emails = load_temp_emails()
        if not temp_emails:
            return jsonify({'success': False, 'error': '该分组下没有临时邮箱'})

        lines.append(group['name'])
        append_temp_email_export_sections(lines, temp_emails)

        log_audit('export', 'group', str(group_id), f"导出临时邮箱分组的 {len(temp_emails)} 个临时邮箱")
    else:
        # 普通分组从 accounts 表获取数据
        accounts = load_accounts(group_id)
        if not accounts:
            return jsonify({'success': False, 'error': '该分组下没有邮箱账号'})

        lines.append(group['name'])
        log_audit('export', 'group', str(group_id), f"导出分组 '{group['name']}' 的 {len(accounts)} 个账号")

        for acc in accounts:
            line = format_account_export_line(acc)
            lines.append(line)

    content = '\n'.join(lines)

    # 生成文件名（使用 URL 编码处理中文）
    filename = f"{group['name']}_accounts_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    encoded_filename = quote(filename)

    # 返回文件下载响应
    return Response(
        content,
        mimetype='text/plain; charset=utf-8',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
        }
    )

def format_account_export_line(account: Dict[str, Any]) -> str:
    if normalize_mail_account_type(
        account.get('account_type'), account.get('provider', ''), account.get('email', '')
    ) in {'imap', 'pop3'}:
        provider = account.get('provider', 'custom')
        imap_password = account.get('imap_password', '')
        if provider == 'custom':
            return f"{account['email']}----{imap_password}----{account.get('imap_host', '')}----{account.get('imap_port', 993)}"
        if normalize_mail_account_type(account.get('account_type'), provider, account.get('email', '')) == 'pop3':
            return f"{account['email']}----{imap_password}----pop3"
        return f"{account['email']}----{imap_password}"
    return f"{account['email']}----{account.get('password', '')}----{account.get('client_id', '')}----{account.get('refresh_token', '')}"


def build_group_export_content(group_ids: List[int]) -> Dict[str, Any]:
    """生成与“导出选中分组”一致的导出内容。"""
    all_lines = []
    exported_group_ids = []
    exported_account_ids = set()
    total_count = 0

    for group_id in group_ids:
        group = get_group_by_id(group_id)
        if not group:
            continue

        if group['name'] == '临时邮箱':
            temp_emails = load_temp_emails()
            if not temp_emails:
                continue

            exported_group_ids.append(group_id)
            all_lines.append(group['name'])
            total_count += append_temp_email_export_sections(all_lines, temp_emails)
            continue

        accounts = [
            account for account in load_accounts(group_id)
            if int(account.get('id') or 0) not in exported_account_ids
        ]
        if not accounts:
            continue

        exported_group_ids.append(group_id)
        all_lines.append(group['name'])
        for acc in accounts:
            exported_account_ids.add(int(acc.get('id') or 0))
            all_lines.append(format_account_export_line(acc))
            total_count += 1

    return {
        'content': '\n'.join(all_lines),
        'lines': all_lines,
        'total_count': total_count,
        'group_ids': exported_group_ids,
    }


def load_accounts_by_ids_for_export(account_ids: List[int]) -> List[Dict[str, Any]]:
    normalized_ids = normalize_account_ids(account_ids)
    if not normalized_ids:
        return []

    db = get_db()
    accounts_by_id = {}
    for chunk_ids in chunk_account_ids(normalized_ids):
        placeholders = ','.join('?' * len(chunk_ids))
        rows = db.execute(f'''
            SELECT a.*, g.name as group_name, g.color as group_color
            FROM accounts a
            LEFT JOIN groups g ON a.group_id = g.id
            WHERE a.id IN ({placeholders})
        ''', chunk_ids).fetchall()
        for account in serialize_account_rows(rows, db):
            accounts_by_id[int(account['id'])] = account

    return [
        accounts_by_id[account_id]
        for account_id in normalized_ids
        if account_id in accounts_by_id
    ]


def build_selected_account_export_content(account_ids: List[int]) -> Dict[str, Any]:
    accounts = load_accounts_by_ids_for_export(account_ids)
    lines = [format_account_export_line(account) for account in accounts]
    return {
        'content': '\n'.join(lines),
        'total_count': len(accounts),
        'account_ids': [int(account['id']) for account in accounts],
    }


def build_all_groups_export_content() -> Dict[str, Any]:
    groups = load_groups()
    return build_group_export_content([group['id'] for group in groups])


@app.route('/api/accounts/export', methods=['GET', 'POST'])
@login_required
def api_export_all_accounts():
    """导出所有邮箱账号为 TXT 文件（需要二次验证）"""
    data = request.get_json(silent=True) if request.method == 'POST' else None
    verify_token = _extract_export_verify_token(data)
    ok, error_response = consume_export_verify_token(verify_token)
    if not ok:
        return error_response


    # 使用 load_accounts 获取所有账号（自动解密）
    accounts = load_accounts()

    if not accounts:
        return jsonify({'success': False, 'error': '没有邮箱账号'})

    # 记录审计日志
    log_audit('export', 'all_accounts', None, f"导出所有账号，共 {len(accounts)} 个")

    # 生成导出内容（格式：email----password----client_id----refresh_token）
    lines = []
    for acc in accounts:
        line = format_account_export_line(acc)
        lines.append(line)

    content = '\n'.join(lines)

    # 生成文件名（使用 URL 编码处理中文）
    filename = f"all_accounts_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    encoded_filename = quote(filename)

    # 返回文件下载响应
    return Response(
        content,
        mimetype='text/plain; charset=utf-8',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
        }
    )


@app.route('/api/accounts/export-selected', methods=['POST'])
@login_required
def api_export_selected_accounts():
    """导出选中分组或选中账号为 TXT 文件（需要二次验证）"""
    data = request.get_json(silent=True) or {}
    group_ids = data.get('group_ids', [])
    account_ids = data.get('account_ids', [])
    verify_token = _extract_export_verify_token(data)

    ok, error_response = consume_export_verify_token(verify_token)
    if not ok:
        return error_response

    if account_ids:
        export_payload = build_selected_account_export_content(account_ids)
        total_count = export_payload['total_count']

        if total_count == 0:
            return jsonify({'success': False, 'error': '选中的账号不存在或没有可导出的邮箱账号'})

        log_audit(
            'export',
            'selected_accounts',
            ','.join(map(str, export_payload['account_ids'])),
            f"导出选中的 {total_count} 个账号"
        )

        filename = f"selected_accounts_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        encoded_filename = quote(filename)

        return Response(
            export_payload['content'],
            mimetype='text/plain; charset=utf-8',
            headers={
                'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
            }
        )

    if not group_ids:
        return jsonify({'success': False, 'error': '请选择要导出的分组'})

    export_payload = build_group_export_content(group_ids)
    total_count = export_payload['total_count']

    if total_count == 0:
        return jsonify({'success': False, 'error': '选中的分组下没有邮箱账号'})

    # 记录审计日志
    log_audit('export', 'selected_groups', ','.join(map(str, export_payload['group_ids'])), f"导出选中分组的 {total_count} 个账号")

    content = export_payload['content']

    # 生成文件名
    filename = f"selected_accounts_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
    encoded_filename = quote(filename)

    # 返回文件下载响应
    return Response(
        content,
        mimetype='text/plain; charset=utf-8',
        headers={
            'Content-Disposition': f"attachment; filename*=UTF-8''{encoded_filename}"
        }
    )


@app.route('/api/export/verify', methods=['POST'])
@login_required
def api_generate_export_verify_token():
    """生成导出验证token（二次验证，含速率限制与会话绑定）"""
    client_ip = request.remote_addr
    allowed, remaining_time = check_rate_limit(client_ip)
    if not allowed:
        return jsonify({
            'success': False,
            'error': f'验证失败次数过多，请在 {remaining_time} 秒后重试'
        }), 429

    data = request.get_json(silent=True) or {}
    password = str(data.get('password', '') or '')

    # 验证密码
    db = get_db()
    cursor = db.execute("SELECT value FROM settings WHERE key = 'login_password'")
    result = cursor.fetchone()

    if not result:
        return jsonify({'success': False, 'error': '系统配置错误'})

    if not verify_login_password(password):
        record_login_failure(client_ip)
        return jsonify({'success': False, 'error': '密码错误'})

    reset_login_attempts(client_ip)

    # 生成一次性验证token并绑定当前登录会话
    verify_token = secrets.token_urlsafe(32)
    session_id = _get_or_init_export_session_id()
    session_version = str(session.get('login_session_version') or get_login_session_version())

    current_time = time.time()
    with export_verify_tokens_lock:
        expired_tokens = [k for k, v in list(export_verify_tokens.items()) if float(v.get('expires', 0)) < current_time]
        for expired_key in expired_tokens:
            export_verify_tokens.pop(expired_key, None)
        if len(export_verify_tokens) >= EXPORT_VERIFY_MAX_ACTIVE_TOKENS:
            oldest_key = min(
                export_verify_tokens,
                key=lambda k: float(export_verify_tokens[k].get('expires', 0)),
            )
            export_verify_tokens.pop(oldest_key, None)
        export_verify_tokens[verify_token] = {
            'ip': client_ip,
            'session_id': session_id,
            'login_session_version': session_version,
            'expires': current_time + 300,  # 5分钟有效期
        }

    return jsonify({'success': True, 'verify_token': verify_token})


# ==================== 邮箱账号 API ====================

def get_account_list_request_args() -> Dict[str, Any]:
    limit_arg = request.args.get('limit')
    limit, offset = normalize_account_pagination(limit_arg, request.args.get('offset', 0))
    sort_by, sort_order = normalize_account_sort(
        request.args.get('sort_by', 'created_at'),
        request.args.get('sort_order', 'desc')
    )
    include_untagged = str(request.args.get('include_untagged', '')).strip().lower() in {'1', 'true', 'yes'}
    return {
        'limit': limit,
        'offset': offset,
        'sort_by': sort_by,
        'sort_order': sort_order,
        'tag_ids': normalize_tag_filter_values(request.args.get('tag_ids', '')),
        'include_untagged': include_untagged,
        'verify_status': normalize_account_verify_status_filter(request.args.get('verify_status', 'all')),
    }


def build_account_list_response(accounts: List[Dict[str, Any]], total: int,
                                limit: Optional[int], offset: int) -> Dict[str, Any]:
    loaded_count = len(accounts)
    effective_limit = limit if limit is not None else loaded_count
    return {
        'success': True,
        'accounts': accounts,
        'total': total,
        'limit': effective_limit,
        'offset': offset,
        'has_more': offset + loaded_count < total,
    }


@app.route('/api/accounts', methods=['GET'])
@login_required
def api_get_accounts():
    """获取所有账号"""
    group_id = request.args.get('group_id', type=int)
    list_args = get_account_list_request_args()
    accounts = load_accounts(
        group_id,
        limit=list_args['limit'],
        offset=list_args['offset'],
        sort_by=list_args['sort_by'],
        sort_order=list_args['sort_order'],
        tag_ids=list_args['tag_ids'],
        include_untagged=list_args['include_untagged'],
        verify_status=list_args['verify_status'],
    )

    # 返回时隐藏敏感信息
    safe_accounts = []
    for acc in accounts:
        safe_accounts.append(serialize_account_summary(acc, {}))
    total = count_accounts(
        group_id,
        tag_ids=list_args['tag_ids'],
        include_untagged=list_args['include_untagged'],
        verify_status=list_args['verify_status'],
    )
    return jsonify(build_account_list_response(
        safe_accounts,
        total,
        list_args['limit'],
        list_args['offset'],
    ))


@app.route('/api/external/accounts', methods=['GET'])
@csrf_exempt
@api_key_required
def api_external_get_accounts():
    """对外 API：通过 API Key 获取邮箱账号列表"""
    group_id = request.args.get('group_id', type=int)
    accounts = load_accounts(group_id, include_descendants=False)

    safe_accounts = []
    for acc in accounts:
        safe_accounts.append(
            serialize_account_summary(
                acc,
                {},
                include_client_meta=False,
                include_imap_meta=False
            )
        )

    return jsonify({
        'success': True,
        'total': len(safe_accounts),
        'accounts': safe_accounts
    })


# ==================== 项目 API ====================

@app.route('/api/projects', methods=['GET'])
@login_required
def api_get_projects():
    return jsonify({'success': True, 'data': {'projects': load_projects()}})


@app.route('/api/projects/<project_key>', methods=['GET'])
@login_required
def api_get_project(project_key):
    project = get_project_by_key(project_key)
    if not project:
        return jsonify({'success': False, 'error': '项目不存在'}), 404
    return jsonify({'success': True, 'data': {'project': project}})


@app.route('/api/projects/start', methods=['POST'])
@login_required
def api_start_project():
    data = request.get_json(silent=True) or {}
    project_key = data.get('project_key', '')
    name = data['name'] if 'name' in data else None
    description = data['description'] if 'description' in data else None
    group_ids_provided = 'group_ids' in data
    group_ids = data.get('group_ids', []) if group_ids_provided else None
    use_alias_email_provided = 'use_alias_email' in data
    use_alias_email = data.get('use_alias_email') if use_alias_email_provided else None

    try:
        project = start_project(
            project_key,
            name=name,
            description=description,
            group_ids=group_ids,
            group_ids_provided=group_ids_provided,
            use_alias_email=use_alias_email,
            use_alias_email_provided=use_alias_email_provided,
        )
        log_audit(
            'start',
            'project',
            project.get('project_key'),
            json.dumps(
                {
                    'created': bool(project.get('created')),
                    'added_count': int(project.get('added_count', 0)),
                    'deleted_count': int(project.get('deleted_count', 0)),
                    'use_alias_email': bool(project.get('use_alias_email', False)),
                },
                ensure_ascii=False,
            ),
        )
        return jsonify({'success': True, 'message': '项目已启动', 'data': project})
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception as exc:
        app.logger.exception('api_start_project failed: %s', sanitize_error_details(str(exc)))
        return jsonify({'success': False, 'error': '启动项目失败，请稍后重试'}), 500


@app.route('/api/projects/<project_key>/accounts', methods=['GET'])
@login_required
def api_get_project_accounts(project_key):
    status = request.args.get('status', '').strip()
    group_id = request.args.get('group_id', type=int)
    provider = request.args.get('provider', '').strip()
    keyword = request.args.get('keyword', '').strip()
    result = load_project_accounts(project_key, status=status, group_id=group_id, provider=provider, keyword=keyword)
    if not result:
        return jsonify({'success': False, 'error': '项目不存在'}), 404
    return jsonify({'success': True, 'data': result})


@app.route('/api/projects/<project_key>/claim-random', methods=['POST'])
@login_required
def api_claim_project_account(project_key):
    data = request.get_json(silent=True) or {}
    caller_id = (data.get('caller_id') or '').strip()
    task_id = (data.get('task_id') or '').strip()
    lease_seconds = data.get('lease_seconds', 600)
    try:
        account = claim_project_account(project_key, caller_id, task_id, lease_seconds)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    except Exception as exc:
        app.logger.exception('api_claim_project_account failed: %s', sanitize_error_details(str(exc)))
        return jsonify({'success': False, 'error': '领取项目邮箱失败，请稍后重试'}), 500

    if not account:
        return jsonify({'success': False, 'error': '没有可领取的项目邮箱'}), 200
    return jsonify({'success': True, 'data': account})


@app.route('/api/projects/<project_key>/complete-success', methods=['POST'])
@login_required
def api_complete_project_success(project_key):
    data = request.get_json(silent=True) or {}
    account_id = data.get('account_id')
    claim_token = (data.get('claim_token') or '').strip()
    caller_id = (data.get('caller_id') or '').strip()
    task_id = (data.get('task_id') or '').strip()
    detail = sanitize_input(data.get('detail', ''), max_length=500)
    if not account_id or not claim_token:
        return jsonify({'success': False, 'error': '缺少 account_id 或 claim_token'}), 400

    if complete_project_account_success(project_key, int(account_id), claim_token, caller_id, task_id, detail):
        return jsonify({'success': True, 'message': '项目账号已标记成功'})
    return jsonify({'success': False, 'error': '项目账号状态不匹配'}), 400


@app.route('/api/projects/<project_key>/complete-failed', methods=['POST'])
@login_required
def api_complete_project_failed(project_key):
    data = request.get_json(silent=True) or {}
    account_id = data.get('account_id')
    claim_token = (data.get('claim_token') or '').strip()
    caller_id = (data.get('caller_id') or '').strip()
    task_id = (data.get('task_id') or '').strip()
    detail = sanitize_input(data.get('detail', ''), max_length=500)
    if not account_id or not claim_token:
        return jsonify({'success': False, 'error': '缺少 account_id 或 claim_token'}), 400

    if complete_project_account_failed(project_key, int(account_id), claim_token, caller_id, task_id, detail):
        return jsonify({'success': True, 'message': '项目账号已标记失败'})
    return jsonify({'success': False, 'error': '项目账号状态不匹配'}), 400


@app.route('/api/projects/<project_key>/release', methods=['POST'])
@login_required
def api_release_project_account(project_key):
    data = request.get_json(silent=True) or {}
    account_id = data.get('account_id')
    claim_token = (data.get('claim_token') or '').strip()
    caller_id = (data.get('caller_id') or '').strip()
    task_id = (data.get('task_id') or '').strip()
    detail = sanitize_input(data.get('detail', ''), max_length=500)
    if not account_id or not claim_token:
        return jsonify({'success': False, 'error': '缺少 account_id 或 claim_token'}), 400

    if release_project_account(project_key, int(account_id), claim_token, caller_id, task_id, detail):
        return jsonify({'success': True, 'message': '项目账号已释放'})
    return jsonify({'success': False, 'error': '项目账号状态不匹配'}), 400


@app.route('/api/projects/<project_key>/reset-failed', methods=['POST'])
@login_required
def api_reset_project_failed(project_key):
    data = request.get_json(silent=True) or {}
    account_id = data.get('account_id')
    detail = sanitize_input(data.get('detail', ''), max_length=500)
    if not account_id:
        return jsonify({'success': False, 'error': '缺少 account_id'}), 400

    if reset_project_account_failed(project_key, int(account_id), detail):
        return jsonify({'success': True, 'message': '失败邮箱已重置为可领取'})
    return jsonify({'success': False, 'error': '项目账号状态不匹配'}), 400


@app.route('/api/projects/<project_key>/remove-account', methods=['POST'])
@login_required
def api_remove_project_account(project_key):
    data = request.get_json(silent=True) or {}
    account_id = data.get('account_id')
    detail = sanitize_input(data.get('detail', ''), max_length=500)
    if not account_id:
        return jsonify({'success': False, 'error': '缺少 account_id'}), 400

    if remove_project_account(project_key, int(account_id), detail):
        return jsonify({'success': True, 'message': '项目邮箱已移除'})
    return jsonify({'success': False, 'error': '项目账号状态不匹配或正在领取中'}), 400


@app.route('/api/projects/<project_key>/restore-account', methods=['POST'])
@login_required
def api_restore_project_account(project_key):
    data = request.get_json(silent=True) or {}
    account_id = data.get('account_id')
    detail = sanitize_input(data.get('detail', ''), max_length=500)
    if not account_id:
        return jsonify({'success': False, 'error': '缺少 account_id'}), 400

    if restore_project_account(project_key, int(account_id), detail):
        return jsonify({'success': True, 'message': '项目邮箱已恢复'})
    return jsonify({'success': False, 'error': '项目账号状态不匹配'}), 400


# ==================== 标签 API ====================

@app.route('/api/tags', methods=['GET'])
@login_required
def api_get_tags():
    """获取所有标签"""
    return jsonify({'success': True, 'tags': get_tags()})


@app.route('/api/tags', methods=['POST'])
@login_required
def api_add_tag():
    """添加标签"""
    data = request.json
    name = sanitize_input(data.get('name', '').strip(), max_length=50)
    color = normalize_hex_color(data.get('color'), '#9ca3af')

    if not name:
        return jsonify({'success': False, 'error': '标签名称不能为空'})

    tag_id = add_tag(name, color)
    if tag_id:
        return jsonify({'success': True, 'tag': {'id': tag_id, 'name': name, 'color': color}})
    else:
        return jsonify({'success': False, 'error': '标签名称已存在'})


@app.route('/api/tags/<int:tag_id>', methods=['DELETE'])
@login_required
def api_delete_tag(tag_id):
    """删除标签"""
    if delete_tag(tag_id):
        return jsonify({'success': True, 'message': '标签已删除'})
    else:
        return jsonify({'success': False, 'error': '删除失败'})


@app.route('/api/accounts/tags', methods=['POST'])
@login_required
def api_batch_manage_tags():
    """批量管理账号标签"""
    data = request.json
    account_ids = data.get('account_ids', [])
    tag_id = data.get('tag_id')
    action = data.get('action')  # add, remove

    if not account_ids or not tag_id or not action:
        return jsonify({'success': False, 'error': '参数不完整'})

    count = 0
    for acc_id in account_ids:
        if action == 'add':
            if add_account_tag(acc_id, tag_id):
                count += 1
        elif action == 'remove':
            if remove_account_tag(acc_id, tag_id):
                count += 1

    return jsonify({'success': True, 'message': f'成功处理 {count} 个账号'})


@app.route('/api/accounts/batch-update-group', methods=['POST'])
@login_required
def api_batch_update_account_group():
    """批量更新账号分组"""
    data = request.json
    account_ids = data.get('account_ids', [])
    group_id = data.get('group_id')

    if not account_ids:
        return jsonify({'success': False, 'error': '请选择要修改的账号'})

    if not group_id:
        return jsonify({'success': False, 'error': '请选择目标分组'})

    # 验证分组存在
    group = get_group_by_id(group_id)
    if not group:
        return jsonify({'success': False, 'error': '目标分组不存在'})

    # 检查是否是临时邮箱分组（系统保留分组）
    if group.get('is_system'):
        return jsonify({'success': False, 'error': '不能移动到系统分组'})

    # 批量更新
    db = get_db()
    try:
        placeholders = ','.join('?' * len(account_ids))
        db.execute(f'''
            UPDATE accounts SET group_id = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id IN ({placeholders})
        ''', [group_id] + account_ids)
        db.commit()
        return jsonify({
            'success': True,
            'message': f'已将 {len(account_ids)} 个账号移动到「{group["name"]}」分组'
        })
    except Exception as e:
        app.logger.exception('api_batch_update_account_group failed: %s', sanitize_error_details(str(e)))
        return jsonify({'success': False, 'error': '批量更新分组失败'})


@app.route('/api/accounts/batch-update-proxy', methods=['POST'])
@login_required
def api_batch_update_account_proxy():
    """批量更新账号级代理配置"""
    data = request.json or {}
    proxy_url = str(data.get('proxy_url', '') or '').strip()
    fallback_proxy_url_1 = str(data.get('fallback_proxy_url_1', '') or '').strip()
    fallback_proxy_url_2 = str(data.get('fallback_proxy_url_2', '') or '').strip()
    try:
        for label, p_url in (
            ('主代理地址', proxy_url),
            ('备用代理 1', fallback_proxy_url_1),
            ('备用代理 2', fallback_proxy_url_2),
        ):
            if p_url:
                validate_proxy_url_outbound(p_url, label)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400

    result = update_accounts_proxy_by_ids(
        data.get('account_ids', []),
        proxy_url,
        fallback_proxy_url_1,
        fallback_proxy_url_2,
    )
    if not result.get('success'):
        return jsonify(result)

    updated_count = result.get('updated_count', 0)
    unchanged_count = result.get('unchanged_count', 0)
    is_clearing = not any((
        str(data.get('proxy_url', '') or '').strip(),
        str(data.get('fallback_proxy_url_1', '') or '').strip(),
        str(data.get('fallback_proxy_url_2', '') or '').strip(),
    ))

    if updated_count:
        action_label = '清空账号代理，改为继承分组代理' if is_clearing else '设置账号代理'
        message = f'已为 {updated_count} 个账号{action_label}'
        if unchanged_count:
            message += f'，{unchanged_count} 个账号无需更新'
    elif unchanged_count:
        message = f'所选 {unchanged_count} 个账号代理配置无需更新'
    else:
        message = '没有可更新的账号'

    return jsonify({
        'success': True,
        'message': message,
        'updated_count': updated_count,
        'updated_accounts': result.get('updated_accounts', []),
        'unchanged_count': unchanged_count,
        'missing_ids': result.get('missing_ids', []),
    })



@app.route('/api/accounts/search', methods=['GET'])
@login_required
def api_search_accounts():
    """搜索账号"""
    query = request.args.get('q', '').strip()
    group_id = request.args.get('group_id', type=int)
    list_args = get_account_list_request_args()

    if not query:
        return jsonify(build_account_list_response([], 0, list_args['limit'], list_args['offset']))

    if len(normalize_account_search_terms(query)) > ACCOUNT_SEARCH_MAX_TERMS:
        return jsonify({'success': False, 'error': f'搜索关键词最多支持 {ACCOUNT_SEARCH_MAX_TERMS} 个'}), 400

    accounts = search_account_records(
        query,
        group_id=group_id,
        limit=list_args['limit'],
        offset=list_args['offset'],
        sort_by=list_args['sort_by'],
        sort_order=list_args['sort_order'],
        tag_ids=list_args['tag_ids'],
        include_untagged=list_args['include_untagged'],
        verify_status=list_args['verify_status'],
    )
    safe_accounts = []
    for acc in accounts:
        safe_accounts.append(serialize_account_summary(acc, {}))

    total = count_accounts(
        group_id,
        query=query,
        tag_ids=list_args['tag_ids'],
        include_untagged=list_args['include_untagged'],
        verify_status=list_args['verify_status'],
    )
    return jsonify(build_account_list_response(
        safe_accounts,
        total,
        list_args['limit'],
        list_args['offset'],
    ))


@app.route('/api/accounts/<int:account_id>', methods=['GET'])
@login_required
def api_get_account(account_id):
    """获取单个账号详情"""
    account = get_account_by_id(account_id)
    if not account:
        return jsonify({'success': False, 'error': '账号不存在'})

    log_audit(
        'view_account_detail',
        'account',
        str(account_id),
        f"查看账号 '{account.get('email', '')}' 详情（含密码字段）"
    )
    return jsonify({
        'success': True,
        'account': {
            'id': account['id'],
            'email': account['email'],
            'has_password': bool(account.get('password')),
            'password': account.get('password', '') or '',
            'client_id': account['client_id'],
            'refresh_token': account['refresh_token'],
            'account_type': account.get('account_type', 'outlook'),
            'provider': account.get('provider', 'outlook'),
            'authorizationtype': normalize_account_authorization_type(account.get('authorizationtype')),
            'imap_host': account.get('imap_host', ''),
            'imap_port': account.get('imap_port', 993),
            'has_imap_password': bool(account.get('imap_password')),
            'imap_password': account.get('imap_password', '') or '',
            'aliases': account.get('aliases', []),
            'alias_count': account.get('alias_count', 0),
            'matched_alias': account.get('matched_alias', ''),
            'forward_enabled': bool(account.get('forward_enabled')),
            'forward_last_checked_at': account.get('forward_last_checked_at', ''),
            'proxy_url': account.get('proxy_url', '') or '',
            'fallback_proxy_url_1': account.get('fallback_proxy_url_1', '') or '',
            'fallback_proxy_url_2': account.get('fallback_proxy_url_2', '') or '',
            'proxy_override_enabled': account_has_proxy_override(account),
            'group_id': account.get('group_id'),
            'group_name': account.get('group_name', '默认分组'),
            'sort_order': normalize_account_sort_order(account.get('sort_order', 0)),
            'remark': account.get('remark', ''),
            'status': account.get('status', 'active'),
            'created_at': account.get('created_at', ''),
            'updated_at': account.get('updated_at', ''),
            'tags': get_account_tags(account['id'])
        }
    })


def parse_alias_payload(raw_aliases: Any) -> List[str]:
    if isinstance(raw_aliases, str):
        values = raw_aliases.replace(',', '\n').splitlines()
    elif isinstance(raw_aliases, (list, tuple, set)):
        values = list(raw_aliases)
    else:
        values = []
    return [str(value or '').strip() for value in values if str(value or '').strip()]


@app.route('/api/accounts/<int:account_id>/aliases', methods=['GET'])
@login_required
def api_get_account_aliases_endpoint(account_id):
    account = get_account_by_id(account_id)
    if not account:
        return jsonify({'success': False, 'error': '账号不存在'}), 404
    return jsonify({
        'success': True,
        'account_id': account_id,
        'email': account.get('email', ''),
        'aliases': account.get('aliases', []),
    })


@app.route('/api/accounts/<int:account_id>/aliases', methods=['PUT'])
@login_required
def api_replace_account_aliases_endpoint(account_id):
    account = get_account_by_id(account_id)
    if not account:
        return jsonify({'success': False, 'error': '账号不存在'}), 404

    data = request.json or {}
    aliases = parse_alias_payload(data.get('aliases', []))
    db = get_db()
    success, cleaned_aliases, errors = replace_account_aliases(account_id, account.get('email', ''), aliases, db)
    if not success:
        db.rollback()
        return jsonify({'success': False, 'error': '；'.join(errors), 'errors': errors}), 400

    db.commit()
    return jsonify({
        'success': True,
        'message': f'已保存 {len(cleaned_aliases)} 个别名',
        'aliases': cleaned_aliases,
    })


@app.route('/api/accounts', methods=['POST'])
@login_required
def api_add_account():
    """添加账号"""
    data = request.json or {}
    account_str = data.get('account_string', '')
    group_id = data.get('group_id', 1)
    account_format = data.get('account_format', 'client_id_refresh_token')
    provider = data.get('provider', 'outlook')
    account_type = normalize_mail_account_type(data.get('account_type'), provider)
    forward_enabled = bool(data.get('forward_enabled', False))
    sort_order = parse_account_sort_order_input(data.get('sort_order')) if 'sort_order' in data else None
    remark = sanitize_input(str(data.get('remark', '') or '').strip(), max_length=500)
    status = normalize_account_status(data.get('status', 'active'))
    tag_ids = normalize_tag_ids_input(data.get('tag_ids', []))
    proxy_url = str(data.get('proxy_url', '') or '').strip()
    fallback_proxy_url_1 = str(data.get('fallback_proxy_url_1', '') or '').strip()
    fallback_proxy_url_2 = str(data.get('fallback_proxy_url_2', '') or '').strip()
    imap_host = (data.get('imap_host', '') or '').strip()
    try:
        default_port = get_provider_connection_meta(provider, '', account_type).get('port', 993) or 993
        imap_port = int(data.get('imap_port', default_port) or default_port)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'IMAP 端口无效'})
    
    if not account_str:
        return jsonify({'success': False, 'error': '请输入账号信息'})

    try:
        for label, p_url in (
            ('主代理地址', proxy_url),
            ('备用代理 1', fallback_proxy_url_1),
            ('备用代理 2', fallback_proxy_url_2),
        ):
            if p_url:
                validate_proxy_url_outbound(p_url, label)
        if imap_host:
            validate_outbound_host(imap_host, '邮件服务器地址')
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    
    # 支持批量导入（多行）
    lines = account_str.strip().split('\n')
    parsed_accounts = []
    invalid_count = 0
    
    for line in lines:
        line = line.strip()
        if not line:
            continue
        
        parsed = parse_account_import(
            line, account_format, provider, imap_host, imap_port, account_type
        )
        if parsed:
            parsed_host = str(parsed.get('imap_host') or '').strip()
            if parsed_host and parsed.get('provider') == 'custom':
                try:
                    validate_outbound_host(parsed_host, '自定义邮件服务器地址')
                except ValueError as exc:
                    return jsonify({'success': False, 'error': str(exc)}), 400
            parsed_accounts.append(parsed)
        else:
            invalid_count += 1

    result = add_accounts_bulk(
        parsed_accounts,
        group_id,
        forward_enabled,
        sort_order,
        remark,
        status,
        tag_ids,
        proxy_url,
        fallback_proxy_url_1,
        fallback_proxy_url_2,
    )
    added = result.get('added_count', 0)
    skipped_count = result.get('skipped_count', 0)
    tagged_count = result.get('tagged_count', 0)
    
    if added > 0:
        message = f'成功添加 {added} 个账号'
        detail_parts = []
        if skipped_count:
            detail_parts.append(f'跳过重复 {skipped_count} 个')
        if invalid_count:
            detail_parts.append(f'格式无效 {invalid_count} 行')
        if detail_parts:
            message += '，' + '，'.join(detail_parts)
        return jsonify({
            'success': True,
            'message': message,
            'added_count': added,
            'skipped_count': skipped_count,
            'invalid_count': invalid_count,
            'tagged_count': tagged_count,
        })
    else:
        return jsonify({
            'success': False,
            'error': '没有新账号被添加（可能格式错误或已存在）',
            'skipped_count': skipped_count,
            'invalid_count': invalid_count,
        })


@app.route('/api/accounts/<int:account_id>', methods=['PUT'])
@login_required
def api_update_account(account_id):
    """更新账号"""
    data = request.json

    # 检查是否只更新状态
    if 'status' in data and len(data) == 1:
        # 只更新状态
        return api_update_account_status(account_id, data['status'])

    current_account = get_account_by_id(account_id) or {}
    email_addr = data.get('email', '')
    password = data['password'] if 'password' in data else current_account.get('password', '')
    client_id = data.get('client_id', '')
    refresh_token = data.get('refresh_token', '')
    account_type = str(data.get('account_type', 'outlook') or 'outlook').strip().lower()
    provider = data.get('provider', 'outlook')
    authorizationtype_provided = 'authorizationtype' in data or 'authorization_type' in data
    authorizationtype = data.get(
        'authorizationtype',
        data.get('authorization_type', current_account.get('authorizationtype', '')),
    )
    imap_host = (data.get('imap_host', '') or '').strip()
    imap_port = data.get('imap_port', 993)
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
        if provider_meta['key'] == 'custom' and not imap_host:
            protocol_label = 'POP3' if is_pop3 else 'IMAP'
            return jsonify({'success': False, 'error': f'自定义 {protocol_label} 必须填写服务器地址'})
        client_id = ''
        refresh_token = ''
        account_type = 'pop3' if is_pop3 else 'imap'
        provider = provider_meta['key']
        authorizationtype = ''
        if provider != 'custom':
            connection_meta = get_provider_connection_meta(provider, email_addr, account_type)
            if not connection_meta.get('host'):
                return jsonify({'success': False, 'error': f'{provider_meta.get("label", provider)}不支持{account_type.upper()}收件协议'})
            imap_host = connection_meta.get('host', '')
            imap_port = connection_meta.get('port', 993)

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
        account_id, email_addr, password, client_id, refresh_token, group_id, sort_order, remark, status,
        account_type, provider, imap_host, imap_port, imap_password, forward_enabled,
        proxy_url, fallback_proxy_url_1, fallback_proxy_url_2,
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
    else:
        return jsonify({'success': False, 'error': '更新失败'})


def api_update_account_status(account_id: int, status: str):
    """只更新账号状态"""
    db = get_db()
    try:
        db.execute('''
            UPDATE accounts
            SET status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
        ''', (status, account_id))
        db.commit()
        return jsonify({'success': True, 'message': '状态更新成功'})
    except Exception:
        return jsonify({'success': False, 'error': '更新失败'})


@app.route('/api/accounts/<int:account_id>/pin', methods=['POST'])
@login_required
def api_toggle_account_pin(account_id: int):
    """置顶或取消置顶单个账号（复用 sort_order >= 2，取消时回退标签同步值 0/1）。"""
    data = request.get_json(silent=True) or {}
    db = get_db()
    row = db.execute('SELECT id, sort_order FROM accounts WHERE id = ?', (account_id,)).fetchone()
    if not row:
        return jsonify({'success': False, 'error': '账号不存在'}), 404

    current_order = normalize_account_sort_order(row['sort_order'], default=0)
    currently_pinned = current_order >= 2
    target_pinned = bool(data['pinned']) if 'pinned' in data else (not currently_pinned)

    if target_pinned:
        max_row = db.execute('SELECT COALESCE(MAX(sort_order), 1) AS max_order FROM accounts').fetchone()
        next_order = max(2, int(max_row['max_order'] or 1) + 1)
        db.execute(
            'UPDATE accounts SET sort_order = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (next_order, account_id),
        )
        new_sort_order = next_order
    else:
        db.execute(
            'UPDATE accounts SET sort_order = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
            (account_id,),
        )
        sync_account_sort_order_with_tags(account_id, db)
        updated = db.execute('SELECT sort_order FROM accounts WHERE id = ?', (account_id,)).fetchone()
        new_sort_order = normalize_account_sort_order(updated['sort_order'] if updated else 0, default=0)

    db.commit()
    return jsonify({
        'success': True,
        'id': account_id,
        'pinned': target_pinned,
        'sort_order': new_sort_order,
    })


@app.route('/api/accounts/batch-pin', methods=['POST'])
@login_required
def api_batch_pin_accounts():
    """批量置顶或取消置顶账号。"""
    data = request.get_json(silent=True) or {}
    raw_ids = data.get('account_ids') or []
    account_ids = []
    for item in raw_ids:
        try:
            aid = int(item)
            if aid > 0:
                account_ids.append(aid)
        except (TypeError, ValueError):
            continue
    if not account_ids:
        return jsonify({'success': False, 'error': '请选择至少一个账号'}), 400

    target_pinned = bool(data.get('pinned', True))
    db = get_db()
    updated_count = 0
    if target_pinned:
        max_row = db.execute('SELECT COALESCE(MAX(sort_order), 1) AS max_order FROM accounts').fetchone()
        next_order = max(2, int(max_row['max_order'] or 1) + 1)
        for aid in account_ids:
            cur = db.execute(
                'UPDATE accounts SET sort_order = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                (next_order, aid),
            )
            if cur.rowcount:
                updated_count += 1
                next_order += 1
    else:
        for aid in account_ids:
            cur = db.execute(
                'UPDATE accounts SET sort_order = 0, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                (aid,),
            )
            if cur.rowcount:
                sync_account_sort_order_with_tags(aid, db)
                updated_count += 1
    db.commit()
    return jsonify({
        'success': True,
        'pinned': target_pinned,
        'updated_count': updated_count,
    })


@app.route('/api/accounts/<int:account_id>', methods=['DELETE'])
@login_required
def api_delete_account(account_id):
    """删除账号"""
    if delete_account_by_id(account_id):
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': '删除失败'})


@app.route('/api/accounts/email/<email_addr>', methods=['DELETE'])
@login_required
def api_delete_account_by_email(email_addr):
    """根据邮箱地址删除账号"""
    if delete_account_by_email(email_addr):
        return jsonify({'success': True})
    else:
        return jsonify({'success': False, 'error': '删除失败'})


@app.route('/api/accounts/batch-delete', methods=['POST'])
@login_required
def api_batch_delete_accounts():
    """批量删除账号"""
    data = request.get_json(silent=True) or {}
    result = delete_accounts_by_ids(data.get('account_ids') or [])
    if not result.get('success'):
        return jsonify({'success': False, 'error': result.get('error', '删除失败')})

    deleted_count = result.get('deleted_count', 0)
    missing_ids = result.get('missing_ids', [])
    message = f'已删除 {deleted_count} 个账号'
    if missing_ids:
        message += f'，忽略 {len(missing_ids)} 个不存在的账号'

    return jsonify({
        'success': True,
        'message': message,
        'deleted_count': deleted_count,
        'deleted_accounts': result.get('deleted_accounts', []),
        'missing_ids': missing_ids,
    })


# ==================== 账号刷新 API ====================
