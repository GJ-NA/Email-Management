from __future__ import annotations

import hashlib
import secrets
import ssl
import threading
import time

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional
from requests.adapters import HTTPAdapter

from email_management_web.mail_datetime import parse_mail_datetime
from email_management_web.mail_transport import create_mail_ssl_context

if TYPE_CHECKING:
    # These segmented files are executed into the shared `email_management`
    # globals at runtime. Importing from the assembled module keeps IDE
    # inspections from flagging the shared names as unresolved.
    from email_management import *  # noqa: F403


DIRECT_PROXY_SENTINEL = "__DIRECT__"
# PySocks 仅在 username 与 password 均为真值时启用 SOCKS5 UserPass。
# 密码为空时会退化为 NO AUTH，Resin 收不到 Platform.Account，粘性租约不会创建。
# 用非空占位密码强制走 UserPass；Resin 在 RESIN_PROXY_TOKEN="" 时接受任意密码。
SOCKS_EMPTY_PASSWORD_PLACEHOLDER = "\x00"


def resolve_socks_proxy_auth(
    username: Optional[str],
    password: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """为 PySocks 规范化认证：有用户名但密码为空时补占位密码，确保发送 UserPass。"""
    if not username:
        return None, None
    if password:
        return username, password
    return username, SOCKS_EMPTY_PASSWORD_PLACEHOLDER


def prepare_proxy_url_for_transport(proxy_url: str) -> str:
    """把代理 URL 转成底层客户端可用的形式（修复 SOCKS 空密码不发认证）。"""
    value = str(proxy_url or "").strip()
    if not value or value == DIRECT_PROXY_SENTINEL:
        return value

    parsed = urlparse(value)
    scheme = (parsed.scheme or "").lower()
    if not scheme.startswith("socks"):
        return value

    username = unquote(parsed.username) if parsed.username else None
    if not username:
        return value

    raw_password = unquote(parsed.password) if parsed.password is not None else None
    auth_user, auth_pass = resolve_socks_proxy_auth(username, raw_password)
    if not auth_user or auth_pass is None:
        return value
    # 已有非空密码且无需改写
    if raw_password:
        return value

    host = parsed.hostname or ""
    if not host:
        return value
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    userinfo = f"{quote(auth_user, safe='')}:{quote(auth_pass, safe='')}"
    if parsed.port is not None:
        netloc = f"{userinfo}@{host}:{parsed.port}"
    else:
        netloc = f"{userinfo}@{host}"
    rebuilt = f"{parsed.scheme}://{netloc}"
    if parsed.path:
        rebuilt += parsed.path
    if parsed.query:
        rebuilt += f"?{parsed.query}"
    if parsed.fragment:
        rebuilt += f"#{parsed.fragment}"
    return rebuilt


def build_proxies(proxy_url: str) -> Optional[Dict[str, str]]:
    """构建 requests 的 proxies 参数"""
    if not proxy_url:
        return None
    transport_url = prepare_proxy_url_for_transport(proxy_url)
    return {"http": transport_url, "https": transport_url}


def build_direct_proxies() -> Dict[str, None]:
    """显式禁用 requests 的环境代理，确保走直连"""
    return {"http": None, "https": None, "all": None}


def normalize_proxy_candidate(proxy_value: Any) -> str:
    value = str(proxy_value or '').strip()
    if not value:
        return ''
    if value.lower() == 'direct' or value == '直连':
        return DIRECT_PROXY_SENTINEL
    return value


def get_proxy_failover_candidates(primary_proxy_url: str = '',
                                  fallback_proxy_urls: Optional[List[str]] = None) -> List[tuple[str, str]]:
    primary = normalize_proxy_candidate(primary_proxy_url)
    if not primary:
        return []

    candidates: List[tuple[str, str]] = [('primary', primary)]
    seen = {primary}

    for index, raw_candidate in enumerate(fallback_proxy_urls or [], start=1):
        candidate = normalize_proxy_candidate(raw_candidate)
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        candidates.append((f'fallback{index}', candidate))

    return candidates


def is_proxy_connection_error(exc: Exception) -> bool:
    if isinstance(exc, requests.exceptions.ProxyError):
        return True
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(exc, requests.exceptions.ConnectionError):
        return False
    message = str(exc).lower()
    return any(marker in message for marker in (
        'socks',
        'proxy',
        'tunnel connection failed',
        'connection refused',
        'host unreachable',
    ))


def should_retry_next_proxy(exc: Exception, proxy_candidate: str) -> bool:
    if proxy_candidate == DIRECT_PROXY_SENTINEL:
        return isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout))
    return is_proxy_connection_error(exc)


def build_mail_fetch_error(exc: Exception, proxy_url: str = '', operation: str = '获取邮件',
                           legacy_code: str = '', legacy_message: str = '',
                           legacy_type: str = '', legacy_status: Optional[int] = None) -> Dict[str, Any]:
    """把代理、网络和超时异常转换成前端可直接展示的错误。"""
    error_type = type(exc).__name__
    raw_details = sanitize_error_details(str(exc)).strip()
    details_lower = raw_details.lower()
    proxy_configured = bool(str(proxy_url or '').strip())
    proxy_failures = getattr(exc, 'proxy_failures', None) or []
    last_proxy_attempt = proxy_failures[-1] if proxy_failures else {}
    proxy_route_available = proxy_configured and last_proxy_attempt.get('proxy', True) is not False
    proxy_related = (
        isinstance(exc, requests.exceptions.ProxyError)
        or any(marker in details_lower for marker in ('proxy', 'socks', 'tunnel connection failed'))
        or (proxy_route_available and is_proxy_connection_error(exc))
    )
    timeout_related = (
        isinstance(exc, (requests.exceptions.Timeout, TimeoutError, socket.timeout))
        or any(marker in details_lower for marker in ('timed out', 'timeout', '超时'))
    )
    tls_related = isinstance(exc, requests.exceptions.SSLError) or any(
        marker in details_lower for marker in ('ssl', 'tls', 'certificate verify failed')
    )
    connection_related = (
        isinstance(exc, (requests.exceptions.ConnectionError, socket.gaierror, ConnectionError))
        or any(marker in details_lower for marker in (
            'connection refused',
            'connection reset',
            'host unreachable',
            'name or service not known',
            'temporary failure in name resolution',
            'network is unreachable',
        ))
    )

    if proxy_related:
        reason_code = 'MAIL_PROXY_FAILED'
        category = 'proxy'
        status = 502
        message = '代理连接失败：无法通过当前代理访问邮件服务，请检查代理地址、端口、认证信息和回退代理设置'
    elif timeout_related:
        reason_code = 'MAIL_NETWORK_TIMEOUT'
        category = 'network'
        status = 504
        message = '网络连接超时：邮件服务未在规定时间内响应，请检查网络、代理和服务地址'
    elif tls_related:
        reason_code = 'MAIL_TLS_FAILED'
        category = 'network'
        status = 502
        message = 'TLS/SSL 连接失败：请检查邮件服务地址、端口和系统证书'
    elif connection_related:
        reason_code = 'MAIL_NETWORK_FAILED'
        category = 'network'
        status = 502
        message = '网络连接失败：无法连接邮件服务，请检查 DNS、防火墙、代理和服务地址'
    else:
        reason_code = 'MAIL_FETCH_EXCEPTION'
        category = 'mail'
        status = 500
        message = legacy_message or f'{operation}失败，请查看详细错误信息'

    if proxy_failures:
        error_details: Any = {
            'exception': raw_details,
            'proxy_attempts': proxy_failures,
        }
    else:
        error_details = raw_details

    payload = build_error_payload(
        legacy_code or reason_code,
        message,
        legacy_type or error_type,
        legacy_status if legacy_status is not None else status,
        error_details,
    )
    payload['reason_code'] = reason_code
    payload['category'] = category
    payload['proxy_configured'] = proxy_configured
    payload['retryable'] = category in {'proxy', 'network'}
    return payload


def format_proxy_for_log(proxy_value: Any) -> str:
    """控制台/日志用代理展示：保留用户名（Resin Platform.Account），隐藏密码。"""
    value = str(proxy_value or '').strip()
    if not value:
        return '直连(未配置应用代理)'
    if value == DIRECT_PROXY_SENTINEL or value.lower() in ('direct', '直连'):
        return 'direct'
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.hostname:
        return sanitize_error_details(value)
    host = parsed.hostname
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is not None:
        host = f'{host}:{port}'
    username = unquote(parsed.username) if parsed.username else None
    if username is not None:
        if parsed.password is not None:
            host = f'{username}:***@{host}'
        else:
            host = f'{username}@{host}'
    return f'{parsed.scheme}://{host}'


def parse_resin_proxy_identity(proxy_value: Any) -> tuple[str, str]:
    """按 Resin V1 规则从代理 URL 用户名解析 Platform / Account（第一个 '.' 分割）。"""
    value = str(proxy_value or '').strip()
    if not value or value == DIRECT_PROXY_SENTINEL:
        return '', ''
    parsed = urlparse(value)
    username = unquote(parsed.username) if parsed.username else ''
    if not username:
        return '', ''
    if '.' in username:
        platform, account = username.split('.', 1)
        return platform, account
    return username, ''


def log_outbound_proxy_usage(context: str, proxy_value: Any = '', *, label: str = '') -> None:
    """记录本次实际使用的代理（受 LOG_LEVEL 控制，默认 INFO 可见）。"""
    display = format_proxy_for_log(proxy_value)
    suffix = f' ({label})' if label else ''
    platform, account = parse_resin_proxy_identity(proxy_value)
    identity = ''
    if platform or account:
        identity = f' | Resin身份 Platform={platform or "(空)"} Account={account or "(空-无粘性租约)"}'
    message = f'[代理] {context}{suffix}: {display}{identity}'
    try:
        app.logger.info(message)
    except Exception:
        pass


def build_request_kwargs_for_proxy(kwargs: Dict[str, Any], proxy_candidate: str) -> Dict[str, Any]:
    request_kwargs = dict(kwargs)
    if proxy_candidate == DIRECT_PROXY_SENTINEL:
        request_kwargs['proxies'] = build_direct_proxies()
        return request_kwargs

    proxies = build_proxies(proxy_candidate)
    if proxies:
        request_kwargs['proxies'] = proxies
    return request_kwargs


_ORIGINAL_REQUESTS_REQUEST = requests.request
_POOLED_HTTP_SESSION_LOCK = threading.Lock()
_POOLED_HTTP_SESSIONS: Dict[str, requests.Session] = {}
_MAIL_ACCESS_TOKEN_CACHE_LOCK = threading.Lock()
_MAIL_ACCESS_TOKEN_CACHE: Dict[tuple, Dict[str, Any]] = {}
_MAIL_TOKEN_INFLIGHT: Dict[tuple, threading.Event] = {}
_GRAPH_PREFERRED_SCOPE_CACHE: Dict[tuple, str] = {}
MAIL_ACCESS_TOKEN_CACHE_MAX_SIZE = 512
MAIL_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS = 180
MAIL_ACCESS_TOKEN_DEFAULT_TTL_SECONDS = 3300


def _hash_secret_for_cache(value: Any) -> str:
    text = str(value or '')
    if not text:
        return ''
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]


def _build_token_cache_key(
    channel: str,
    client_id: str,
    refresh_token: str,
    proxy_url: Optional[str] = None,
    fallback_proxy_urls: Optional[List[str]] = None,
) -> tuple:
    return (
        str(channel or '').strip().lower(),
        str(client_id or '').strip(),
        _hash_secret_for_cache(refresh_token),
        str(proxy_url or '').strip(),
        tuple(str(item or '').strip() for item in (fallback_proxy_urls or [])),
    )


def clear_mail_runtime_caches() -> None:
    """清空运行期 access_token 与 scope 缓存（用于测试隔离或强制重置）。"""
    with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
        _MAIL_ACCESS_TOKEN_CACHE.clear()
        _GRAPH_PREFERRED_SCOPE_CACHE.clear()


def cache_mail_access_token(
    channel: str,
    client_id: str,
    refresh_token: str,
    access_token: str,
    expires_in: Any = None,
    proxy_url: Optional[str] = None,
    fallback_proxy_urls: Optional[List[str]] = None,
) -> None:
    """将已获取的 access_token 写入内存缓存，供验活收件探测与后续读信直接复用。"""
    if not client_id or not refresh_token or not access_token:
        return
    cache_key = _build_token_cache_key(channel, client_id, refresh_token, proxy_url, fallback_proxy_urls)
    ttl = _compute_access_token_cache_ttl(expires_in)
    with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
        if len(_MAIL_ACCESS_TOKEN_CACHE) >= MAIL_ACCESS_TOKEN_CACHE_MAX_SIZE:
            now_mono = time.monotonic()
            expired_keys = [
                k for k, v in _MAIL_ACCESS_TOKEN_CACHE.items()
                if v.get('expires_at', 0.0) <= now_mono
            ]
            for k in expired_keys:
                _MAIL_ACCESS_TOKEN_CACHE.pop(k, None)
            while len(_MAIL_ACCESS_TOKEN_CACHE) >= MAIL_ACCESS_TOKEN_CACHE_MAX_SIZE:
                _MAIL_ACCESS_TOKEN_CACHE.pop(next(iter(_MAIL_ACCESS_TOKEN_CACHE)))
        _MAIL_ACCESS_TOKEN_CACHE[cache_key] = {
            'access_token': str(access_token),
            'expires_at': time.monotonic() + ttl,
        }


def is_permanent_mail_auth_error(error_value: Any) -> bool:
    text = str(error_value or '').lower()
    if not text:
        return False
    # AADSTS50196 ("client request loop") 是微软并发限流/防循环保护，虽外层 error=invalid_grant，
    # 但属于瞬时限流而非账号永久失效，不能直接判死，应交由低并发二轮复核。
    if 'aadsts50196' in text or 'client request loop' in text:
        return False
    return any(marker in text for marker in (
        'invalid_grant',
        'aadsts70000',
        'aadsts70008',
        'aadsts700082',
        'aadsts50076',
        'aadsts50079',
        'aadsts50126',
        'aadsts50057',
        'service abuse mode',
        'account is locked',
        'suspended',
        'unauthorized_client',
        'invalid_client',
    ))


def is_transient_mail_error(error_value: Any) -> bool:
    text = str(error_value or '').lower()
    if not text or is_permanent_mail_auth_error(text):
        return False
    return any(marker in text for marker in (
        'aadsts50196',
        'client request loop',
        'timed out',
        'timeout',
        '超时',
        'connection reset',
        'reset by peer',
        'connection refused',
        'connection aborted',
        'connectionerror',
        'remote disconnected',
        'server disconnected',
        'broken pipe',
        'proxyerror',
        'mail_proxy_failed',
        'mail_network_timeout',
        'mail_connection_failed',
        'tunnel connection failed',
        'failed to establish a new connection',
        'max retries exceeded',
        'socks',
        '代理',
        '429',
        'too many requests',
        'throttl',
        'concurrency',
        'rate limit',
        'temporarily unavailable',
        'service unavailable',
        'serviceunavailable',
        'internalservererror',
        'generalexception',
        'not connected',
        'try again',
        '500',
        '502',
        '503',
        '504',
        'eof occurred',
        'unexpected eof',
        'ssl',
        'handshake',
        'name or service not known',
        'winerror 10054',
        'winerror 10060',
        'authenticate failed',
        'email_fetch_failed',
        'imap_fetch_failed',
        'imap_auth_failed',
    ))


def invalidate_cached_mail_access_token(
    channel: str,
    client_id: str,
    refresh_token: str,
    proxy_url: Optional[str] = None,
    fallback_proxy_urls: Optional[List[str]] = None,
) -> None:
    cache_key = _build_token_cache_key(channel, client_id, refresh_token, proxy_url, fallback_proxy_urls)
    with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
        _MAIL_ACCESS_TOKEN_CACHE.pop(cache_key, None)


def _compute_access_token_cache_ttl(expires_in: Any) -> float:
    try:
        raw_ttl = int(expires_in)
    except (TypeError, ValueError):
        return float(MAIL_ACCESS_TOKEN_DEFAULT_TTL_SECONDS)
    if raw_ttl <= 0:
        return 60.0
    adjusted = raw_ttl - MAIL_ACCESS_TOKEN_REFRESH_MARGIN_SECONDS
    return float(max(60, min(adjusted, MAIL_ACCESS_TOKEN_DEFAULT_TTL_SECONDS)))


def _fetch_or_cache_access_token(
    channel: str,
    client_id: str,
    refresh_token: str,
    proxy_url: Optional[str],
    fallback_proxy_urls: Optional[List[str]],
    fetcher: Callable[[], Dict[str, Any]],
    *,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """线程安全的 access_token 缓存 + 并发 Singleflight 合并。"""
    if not client_id or not refresh_token:
        return fetcher()

    cache_key = _build_token_cache_key(channel, client_id, refresh_token, proxy_url, fallback_proxy_urls)
    now = time.monotonic()

    wait_event = None
    is_leader = False
    with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
        if not force_refresh:
            cached = _MAIL_ACCESS_TOKEN_CACHE.get(cache_key)
            if cached and cached.get('expires_at', 0.0) > now:
                return {
                    'success': True,
                    'access_token': cached['access_token'],
                    'cached': True,
                }
            if cached:
                _MAIL_ACCESS_TOKEN_CACHE.pop(cache_key, None)

        existing_event = _MAIL_TOKEN_INFLIGHT.get(cache_key)
        if existing_event is not None and not force_refresh:
            wait_event = existing_event
        else:
            wait_event = threading.Event()
            _MAIL_TOKEN_INFLIGHT[cache_key] = wait_event
            is_leader = True

    if not is_leader and wait_event is not None:
        wait_event.wait(timeout=max(5, int(HTTP_REQUEST_TIMEOUT)))
        now_after_wait = time.monotonic()
        with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
            cached = _MAIL_ACCESS_TOKEN_CACHE.get(cache_key)
            if cached and cached.get('expires_at', 0.0) > now_after_wait:
                return {
                    'success': True,
                    'access_token': cached['access_token'],
                    'cached': True,
                }
        return fetcher()

    try:
        result = fetcher()
        if result.get('success') and result.get('access_token'):
            ttl = _compute_access_token_cache_ttl(result.get('expires_in'))
            with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
                if len(_MAIL_ACCESS_TOKEN_CACHE) >= MAIL_ACCESS_TOKEN_CACHE_MAX_SIZE:
                    expired_keys = [
                        k for k, v in _MAIL_ACCESS_TOKEN_CACHE.items()
                        if v.get('expires_at', 0.0) <= time.monotonic()
                    ]
                    for k in expired_keys:
                        _MAIL_ACCESS_TOKEN_CACHE.pop(k, None)
                    while len(_MAIL_ACCESS_TOKEN_CACHE) >= MAIL_ACCESS_TOKEN_CACHE_MAX_SIZE:
                        _MAIL_ACCESS_TOKEN_CACHE.pop(next(iter(_MAIL_ACCESS_TOKEN_CACHE)))
                _MAIL_ACCESS_TOKEN_CACHE[cache_key] = {
                    'access_token': result['access_token'],
                    'expires_at': time.monotonic() + ttl,
                }
        return result
    finally:
        with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
            current_event = _MAIL_TOKEN_INFLIGHT.get(cache_key)
            if current_event is wait_event:
                _MAIL_TOKEN_INFLIGHT.pop(cache_key, None)
        if wait_event is not None:
            wait_event.set()


def _get_pooled_http_session(*, is_direct: bool = False) -> requests.Session:
    pool_key = 'direct' if is_direct else 'default'
    with _POOLED_HTTP_SESSION_LOCK:
        session = _POOLED_HTTP_SESSIONS.get(pool_key)
        if session is None:
            from http.cookiejar import DefaultCookiePolicy

            session = requests.Session()
            session.trust_env = not is_direct
            # 严禁跨账号共享 Cookie（特别是微软 OAuth 返回的 fpc/stsservicecookie），
            # 否则 75+ 次批量验活共享同一个 fpc Cookie 会触发全进程级 AADSTS50196 限流！
            session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
            adapter = HTTPAdapter(pool_connections=32, pool_maxsize=64)
            session.mount('https://', adapter)
            session.mount('http://', adapter)
            _POOLED_HTTP_SESSIONS[pool_key] = session
        return session


def _send_pooled_http_request(method: str, url: str, *, is_direct: bool = False, **kwargs):
    if requests.request is not _ORIGINAL_REQUESTS_REQUEST:
        return requests.request(method, url, **kwargs)
    session = _get_pooled_http_session(is_direct=is_direct)
    return session.request(method, url, **kwargs)


def request_with_proxy_failover(method: str, url: str, *, proxy_url: str = None,
                                fallback_proxy_urls: Optional[List[str]] = None, **kwargs):
    validate_outbound_url(url, '请求地址')
    candidates = get_proxy_failover_candidates(proxy_url or '', fallback_proxy_urls)
    if not candidates:
        log_outbound_proxy_usage(f'{method.upper()} {url}', '')
        return _send_pooled_http_request(method, url, is_direct=False, **kwargs)

    last_exc = None
    proxy_failures = []
    for index, (label, candidate) in enumerate(candidates):
        if candidate and candidate != DIRECT_PROXY_SENTINEL:
            validate_proxy_url_outbound(candidate, '代理地址')
        log_outbound_proxy_usage(f'{method.upper()} {url}', candidate, label=label)
        request_kwargs = build_request_kwargs_for_proxy(kwargs, candidate)
        try:
            response = _send_pooled_http_request(
                method,
                url,
                is_direct=(candidate == DIRECT_PROXY_SENTINEL),
                **request_kwargs,
            )
            if index > 0:
                app.logger.warning(
                    "Proxy candidate %s succeeded for %s %s after previous failures",
                    label,
                    method.upper(),
                    url,
                )
            return response
        except Exception as exc:
            last_exc = exc
            proxy_failures.append({
                'candidate': label,
                'proxy': candidate != DIRECT_PROXY_SENTINEL,
                'type': type(exc).__name__,
                'details': sanitize_error_details(str(exc)),
            })
            try:
                exc.proxy_failures = list(proxy_failures)
            except Exception:
                pass
            if index == len(candidates) - 1 or not should_retry_next_proxy(exc, candidate):
                raise
            app.logger.warning(
                "Proxy candidate %s failed for %s %s: %s",
                label,
                method.upper(),
                url,
                sanitize_error_details(str(exc)),
            )

    if last_exc:
        raise last_exc
    raise RuntimeError(f"请求失败: {method.upper()} {url}")


def post_with_proxy_fallback(url: str, *, proxy_url: str = None,
                             fallback_proxy_urls: Optional[List[str]] = None, **kwargs):
    return request_with_proxy_failover(
        'post',
        url,
        proxy_url=proxy_url,
        fallback_proxy_urls=fallback_proxy_urls,
        **kwargs
    )


GRAPH_DEFAULT_TOKEN_SCOPE = "https://graph.microsoft.com/.default"


def build_graph_refresh_scope(graph_scopes: List[str]) -> str:
    scopes = [scope for scope in graph_scopes if scope]
    if 'offline_access' in OAUTH_SCOPES:
        scopes.append('offline_access')
    return ' '.join(scopes)


def get_graph_token_scope_candidates(include_original_scope_fallback: bool = False) -> List[tuple[str, str]]:
    configured_graph_scopes = [
        scope for scope in OAUTH_GRAPH_SCOPES
        if str(scope or '').startswith('https://graph.microsoft.com/')
    ]
    read_graph_scopes = [
        scope for scope in configured_graph_scopes
        if scope != 'https://graph.microsoft.com/Mail.ReadWrite'
    ]
    raw_candidates = [
        ('configured', build_graph_refresh_scope(configured_graph_scopes)),
        ('read', build_graph_refresh_scope(read_graph_scopes)),
        ('default', GRAPH_DEFAULT_TOKEN_SCOPE),
    ]
    if include_original_scope_fallback:
        raw_candidates.append(('original', ''))

    candidates = []
    seen_scopes = set()
    for label, scope in raw_candidates:
        if scope in seen_scopes:
            continue
        seen_scopes.add(scope)
        candidates.append((label, scope))
    return candidates


def is_graph_token_scope_retryable_response(response) -> bool:
    if response.status_code not in {400, 401, 403}:
        return False
    details = get_response_details(response)
    if isinstance(details, dict):
        error_code = str(details.get('error') or '').strip().lower()
        details_text = json.dumps(details, ensure_ascii=True).lower()
    else:
        error_code = ''
        details_text = str(details or '').lower()

    if error_code in {'invalid_scope', 'consent_required', 'interaction_required'}:
        return True
    return any(marker in details_text for marker in (
        'aadsts90023',
        'aadsts70000',
        'aadsts70011',
        'no applicable permissions',
        'requested are unauthorized or expired',
        'consent',
        'invalid scope',
    ))


def request_graph_token_response(client_id: str, refresh_token: str, proxy_url: str = None,
                                 fallback_proxy_urls: Optional[List[str]] = None,
                                 include_original_scope_fallback: bool = False):
    """请求 Graph token，优先复用上次成功的 scope，避免无效 scope 反复试错。"""
    last_response = None
    candidates = get_graph_token_scope_candidates(include_original_scope_fallback)
    scope_cache_key = (str(client_id or '').strip(), _hash_secret_for_cache(refresh_token))
    if not include_original_scope_fallback:
        with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
            preferred_scope = _GRAPH_PREFERRED_SCOPE_CACHE.get(scope_cache_key)
        if preferred_scope:
            preferred_items = [item for item in candidates if item[1] == preferred_scope]
            other_items = [item for item in candidates if item[1] != preferred_scope]
            if preferred_items:
                candidates = preferred_items + other_items

    for index, (_label, scope) in enumerate(candidates):
        data = {
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }
        if scope:
            data["scope"] = scope

        response = post_with_proxy_fallback(
            TOKEN_URL_GRAPH,
            data=data,
            timeout=HTTP_REQUEST_TIMEOUT,
            proxy_url=proxy_url,
            fallback_proxy_urls=fallback_proxy_urls,
        )
        last_response = response
        if response.status_code == 200:
            if scope and not include_original_scope_fallback:
                with _MAIL_ACCESS_TOKEN_CACHE_LOCK:
                    if len(_GRAPH_PREFERRED_SCOPE_CACHE) >= MAIL_ACCESS_TOKEN_CACHE_MAX_SIZE:
                        _GRAPH_PREFERRED_SCOPE_CACHE.pop(next(iter(_GRAPH_PREFERRED_SCOPE_CACHE)))
                    _GRAPH_PREFERRED_SCOPE_CACHE[scope_cache_key] = scope
            return response
        if index == len(candidates) - 1 or not is_graph_token_scope_retryable_response(response):
            return response

    return last_response


def get_with_proxy_fallback(url: str, *, proxy_url: str = None,
                            fallback_proxy_urls: Optional[List[str]] = None, **kwargs):
    return request_with_proxy_failover(
        'get',
        url,
        proxy_url=proxy_url,
        fallback_proxy_urls=fallback_proxy_urls,
        **kwargs
    )


def create_mail_proxy_socket(host: str, port: int, timeout: float, proxy_url: str):
    """Create a socket with its own proxy settings, never process-wide defaults."""
    if not socks:
        raise RuntimeError('PySocks is required for mail proxy connections')
    validate_outbound_host(host, '邮件服务器地址')
    validate_proxy_url_outbound(proxy_url, '邮件代理地址')
    parsed = urlparse(proxy_url)
    scheme = (parsed.scheme or '').lower()
    proxy_type_map = {
        'socks5': socks.SOCKS5,
        'socks5h': socks.SOCKS5,
        'socks4': socks.SOCKS4,
        'http': socks.HTTP,
        'https': socks.HTTP,
    }
    proxy_type = proxy_type_map.get(scheme)
    if not proxy_type or not parsed.hostname or not parsed.port:
        raise ValueError('Invalid mail proxy URL')

    username = unquote(parsed.username) if parsed.username else None
    # 区分「无密码字段」与「空密码」：password 可能是 ''
    password = unquote(parsed.password) if parsed.password is not None else None
    username, password = resolve_socks_proxy_auth(username, password)
    rdns = scheme == 'socks5h'
    log_outbound_proxy_usage('IMAP socket', proxy_url)

    return socks.create_connection(
        (host, port), timeout=timeout, proxy_type=proxy_type,
        proxy_addr=parsed.hostname, proxy_port=parsed.port, proxy_rdns=rdns,
        proxy_username=username, proxy_password=password,
    )


def wrap_mail_proxy_socket(host, port, timeout, proxy_url, context):
    sock = create_mail_proxy_socket(host, port, timeout, proxy_url)
    try:
        return context.wrap_socket(sock, server_hostname=host)
    except Exception:
        sock.close()
        raise


class ProxyIMAP4SSL(imaplib.IMAP4_SSL):
    def __init__(self, host, port, *, proxy_url, ssl_context, timeout):
        self.proxy_url = proxy_url
        super().__init__(host, port, ssl_context=ssl_context, timeout=timeout)

    def _create_socket(self, timeout):
        return wrap_mail_proxy_socket(
            self.host, self.port, timeout, self.proxy_url, self.ssl_context
        )


class ProxyPOP3SSL(poplib.POP3_SSL):
    def __init__(self, host, port, *, proxy_url, context, timeout):
        self.proxy_url = proxy_url
        super().__init__(host, port, context=context, timeout=timeout)

    def _create_socket(self, timeout):
        return wrap_mail_proxy_socket(
            self.host, self.port, timeout, self.proxy_url, self.context
        )


def get_access_token_graph_result(client_id: str, refresh_token: str, proxy_url: str = None,
                                  fallback_proxy_urls: Optional[List[str]] = None,
                                  force_refresh: bool = False) -> Dict[str, Any]:
    """获取 Graph API access_token（含内存缓存与并发合并）"""
    def _fetch() -> Dict[str, Any]:
        try:
            res = request_graph_token_response(
                client_id,
                refresh_token,
                proxy_url,
                fallback_proxy_urls,
            )

            if res.status_code != 200:
                details = get_response_details(res)
                return {
                    "success": False,
                    "error": build_error_payload(
                        "GRAPH_TOKEN_FAILED",
                        "获取访问令牌失败",
                        "GraphAPIError",
                        res.status_code,
                        details
                    )
                }

            payload = res.json()
            access_token = payload.get("access_token")
            if not access_token:
                return {
                    "success": False,
                    "error": build_error_payload(
                        "GRAPH_TOKEN_MISSING",
                        "获取访问令牌失败",
                        "GraphAPIError",
                        res.status_code,
                        payload
                    )
                }

            return {
                "success": True,
                "access_token": access_token,
                "expires_in": payload.get("expires_in"),
            }
        except Exception as exc:
            return {
                "success": False,
                "error": build_mail_fetch_error(
                    exc,
                    proxy_url,
                    '获取访问令牌',
                    legacy_code='GRAPH_TOKEN_EXCEPTION',
                    legacy_message='获取访问令牌失败',
                    legacy_status=500,
                )
            }

    return _fetch_or_cache_access_token(
        'graph',
        client_id,
        refresh_token,
        proxy_url,
        fallback_proxy_urls,
        _fetch,
        force_refresh=force_refresh,
    )


def get_access_token_graph(client_id: str, refresh_token: str, proxy_url: str = None,
                           fallback_proxy_urls: Optional[List[str]] = None) -> Optional[str]:
    """获取 Graph API access_token"""
    result = get_access_token_graph_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if result.get("success"):
        return result.get("access_token")
    return None


def get_emails_graph(client_id: str, refresh_token: str, folder: str = 'inbox', skip: int = 0,
                     top: int = 20, proxy_url: str = None,
                     fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    """使用 Graph API 获取邮件列表（支持分页和文件夹选择）"""
    token_result = get_access_token_graph_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not token_result.get("success"):
        return {"success": False, "error": token_result.get("error")}

    access_token = token_result.get("access_token")

    try:
        # 根据文件夹类型选择 API 端点
        # 使用 Well-known folder names，这些是 Microsoft Graph API 的标准文件夹名称
        folder_map = {
            'inbox': 'inbox',
            'junkemail': 'junkemail',  # 垃圾邮件的标准名称
            'deleteditems': 'deleteditems',  # 已删除邮件的标准名称
            'trash': 'deleteditems'  # 垃圾箱的别名
        }
        folder_name = folder_map.get(folder.lower(), 'inbox')

        url = f"https://graph.microsoft.com/v1.0/me/mailFolders/{folder_name}/messages"
        params = {
            "$top": top,
            "$skip": skip,
            "$select": "id,subject,from,toRecipients,receivedDateTime,isRead,hasAttachments,bodyPreview",
            "$orderby": "receivedDateTime desc"
        }
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Prefer": "outlook.body-content-type='text'"
        }

        res = get_with_proxy_fallback(
            url,
            headers=headers,
            params=params,
            timeout=HTTP_REQUEST_TIMEOUT,
            proxy_url=proxy_url,
            fallback_proxy_urls=fallback_proxy_urls,
        )

        if res.status_code == 401 and token_result.get("cached"):
            invalidate_cached_mail_access_token('graph', client_id, refresh_token, proxy_url, fallback_proxy_urls)
            refreshed = get_access_token_graph_result(
                client_id, refresh_token, proxy_url, fallback_proxy_urls, force_refresh=True
            )
            if refreshed.get("success") and refreshed.get("access_token"):
                headers["Authorization"] = f"Bearer {refreshed['access_token']}"
                res = get_with_proxy_fallback(
                    url,
                    headers=headers,
                    params=params,
                    timeout=HTTP_REQUEST_TIMEOUT,
                    proxy_url=proxy_url,
                    fallback_proxy_urls=fallback_proxy_urls,
                )

        if res.status_code != 200:
            details = get_response_details(res)
            return {
                "success": False,
                "error": build_error_payload(
                    "EMAIL_FETCH_FAILED",
                    "获取邮件失败，请检查账号配置",
                    "GraphAPIError",
                    res.status_code,
                    details
                )
            }

        return {"success": True, "emails": res.json().get("value", [])}
    except Exception as exc:
        return {
            "success": False,
            "error": build_mail_fetch_error(
                exc,
                proxy_url,
                '获取邮件',
                legacy_code='EMAIL_FETCH_FAILED',
                legacy_message='获取邮件失败，请检查账号配置',
                legacy_status=500,
            )
        }


def get_raw_email_graph(client_id: str, refresh_token: str, message_id: str, proxy_url: str = None,
                        fallback_proxy_urls: Optional[List[str]] = None) -> Optional[bytes]:
    """使用 Graph API 获取原始 MIME 邮件源码。"""
    access_token = get_access_token_graph(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not access_token:
        return None

    try:
        encoded_message_id = quote(str(message_id), safe='')
        url = f"https://graph.microsoft.com/v1.0/me/messages/{encoded_message_id}/$value"
        headers = {
            "Authorization": f"Bearer {access_token}",
        }
        res = get_with_proxy_fallback(
            url,
            headers=headers,
            timeout=HTTP_REQUEST_TIMEOUT,
            proxy_url=proxy_url,
            fallback_proxy_urls=fallback_proxy_urls,
        )
        if res.status_code != 200:
            return None
        return res.content
    except Exception:
        return None


def get_email_detail_graph_result(client_id: str, refresh_token: str, message_id: str, proxy_url: str = None,
                                  fallback_proxy_urls: Optional[List[str]] = None,
                                  folder: str = '') -> Dict[str, Any]:
    """使用 Graph API 获取邮件详情（包含结构化错误；传入 folder 时限定在对应文件夹内读取）"""
    token_result = get_access_token_graph_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not token_result.get('success'):
        return {'success': False, 'error': token_result.get('error')}

    access_token = token_result.get('access_token')
    try:
        encoded_message_id = quote(str(message_id), safe='')
        normalized_folder = normalize_folder_name(folder) if folder else ''
        if normalized_folder in {'inbox', 'junkemail'}:
            url = f"https://graph.microsoft.com/v1.0/me/mailFolders/{normalized_folder}/messages/{encoded_message_id}"
        else:
            url = f"https://graph.microsoft.com/v1.0/me/messages/{encoded_message_id}"
        params = {
            "$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,isRead,hasAttachments,body,bodyPreview"
        }
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Prefer": "outlook.body-content-type='html'"
        }

        res = get_with_proxy_fallback(
            url,
            headers=headers,
            params=params,
            timeout=HTTP_REQUEST_TIMEOUT,
            proxy_url=proxy_url,
            fallback_proxy_urls=fallback_proxy_urls,
        )

        if res.status_code == 401 and token_result.get('cached'):
            invalidate_cached_mail_access_token('graph', client_id, refresh_token, proxy_url, fallback_proxy_urls)
            refreshed = get_access_token_graph_result(
                client_id, refresh_token, proxy_url, fallback_proxy_urls, force_refresh=True
            )
            if refreshed.get('success') and refreshed.get('access_token'):
                headers["Authorization"] = f"Bearer {refreshed['access_token']}"
                res = get_with_proxy_fallback(
                    url,
                    headers=headers,
                    params=params,
                    timeout=HTTP_REQUEST_TIMEOUT,
                    proxy_url=proxy_url,
                    fallback_proxy_urls=fallback_proxy_urls,
                )

        if res.status_code != 200:
            details = get_response_details(res)
            return {
                'success': False,
                'error': build_error_payload(
                    'EMAIL_DETAIL_FETCH_FAILED',
                    '获取邮件详情失败',
                    'GraphAPIError',
                    res.status_code,
                    details,
                ),
            }

        return {'success': True, 'detail': res.json()}
    except Exception as exc:
        return {
            'success': False,
            'error': build_mail_fetch_error(
                exc,
                proxy_url,
                '获取邮件详情',
                legacy_code='EMAIL_DETAIL_FETCH_FAILED',
                legacy_message='获取邮件详情失败',
                legacy_status=500,
            ),
        }


def get_email_detail_graph(client_id: str, refresh_token: str, message_id: str, proxy_url: str = None,
                           fallback_proxy_urls: Optional[List[str]] = None) -> Optional[Dict]:
    """使用 Graph API 获取邮件详情"""
    result = get_email_detail_graph_result(
        client_id, refresh_token, message_id, proxy_url, fallback_proxy_urls
    )
    if result.get('success'):
        return result.get('detail')
    return None


def mark_emails_read_graph_result(client_id: str, refresh_token: str, message_ids: List[str],
                                  proxy_url: str = None,
                                  fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    """使用 Graph API 批量标记邮件为已读"""
    normalized_ids = [str(message_id or '').strip() for message_id in (message_ids or []) if str(message_id or '').strip()]
    if not normalized_ids:
        return {
            'success': False,
            'success_count': 0,
            'failed_count': 0,
            'updated_ids': [],
            'errors': ['message_ids 不能为空'],
        }

    token_result = get_access_token_graph_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not token_result.get('success'):
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(normalized_ids),
            'updated_ids': [],
            'errors': [token_result.get('error')],
        }

    access_token = token_result.get('access_token')
    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json',
    }

    batch_size = 20
    updated_ids: List[str] = []
    errors: List[Any] = []

    for index in range(0, len(normalized_ids), batch_size):
        batch = normalized_ids[index:index + batch_size]
        batch_requests = []
        for batch_index, message_id in enumerate(batch):
            batch_requests.append({
                'id': str(batch_index),
                'method': 'PATCH',
                'url': f'/me/messages/{quote(str(message_id), safe="")}',
                'headers': {
                    'Content-Type': 'application/json',
                },
                'body': {
                    'isRead': True,
                },
            })

        try:
            response = request_with_proxy_failover(
                'post',
                'https://graph.microsoft.com/v1.0/$batch',
                headers=headers,
                json={'requests': batch_requests},
                timeout=HTTP_REQUEST_TIMEOUT,
                proxy_url=proxy_url,
                fallback_proxy_urls=fallback_proxy_urls,
            )
        except Exception as exc:
            errors.extend({
                'id': message_id,
                'error': build_error_payload(
                    'EMAIL_MARK_READ_FAILED',
                    '标记邮件已读失败',
                    type(exc).__name__,
                    500,
                    str(exc)
                )
            } for message_id in batch)
            continue

        if response.status_code != 200:
            error_payload = build_error_payload(
                'EMAIL_MARK_READ_FAILED',
                '标记邮件已读失败',
                'GraphAPIError',
                response.status_code,
                get_response_details(response)
            )
            errors.extend({'id': message_id, 'error': error_payload} for message_id in batch)
            continue

        response_items = response.json().get('responses', [])
        response_map = {str(item.get('id')): item for item in response_items}

        for batch_index, message_id in enumerate(batch):
            item = response_map.get(str(batch_index))
            status_code = int(item.get('status', 0) or 0) if item else 0
            if status_code in {200, 202, 204}:
                updated_ids.append(message_id)
                continue

            error_body = item.get('body') if item else ''
            errors.append({
                'id': message_id,
                'error': build_error_payload(
                    'EMAIL_MARK_READ_FAILED',
                    '标记邮件已读失败',
                    'GraphAPIError',
                    status_code or 500,
                    error_body or '批处理返回空响应'
                )
            })

    success_count = len(updated_ids)
    failed_count = len(normalized_ids) - success_count
    return {
        'success': failed_count == 0,
        'success_count': success_count,
        'failed_count': failed_count,
        'updated_ids': updated_ids,
        'errors': errors,
    }


def get_email_attachments_graph(client_id: str, refresh_token: str, message_id: str, proxy_url: str = None,
                                fallback_proxy_urls: Optional[List[str]] = None) -> Optional[List[Dict[str, Any]]]:
    """使用 Graph API 获取邮件附件列表"""
    access_token = get_access_token_graph(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not access_token:
        return None

    try:
        encoded_message_id = quote(str(message_id), safe='')
        url = f"https://graph.microsoft.com/v1.0/me/messages/{encoded_message_id}/attachments"
        headers = {
            "Authorization": f"Bearer {access_token}",
        }
        params = {
            "$select": "id,name,contentType,size,isInline"
        }

        res = get_with_proxy_fallback(
            url,
            headers=headers,
            params=params,
            timeout=HTTP_REQUEST_TIMEOUT,
            proxy_url=proxy_url,
            fallback_proxy_urls=fallback_proxy_urls,
        )

        if res.status_code != 200:
            return None

        attachments = []
        for index, item in enumerate(res.json().get("value", []), start=1):
            attachments.append({
                "id": item.get("id", ""),
                "name": sanitize_attachment_filename(item.get("name", ""), f"attachment-{index}"),
                "content_type": item.get("contentType", "application/octet-stream") or "application/octet-stream",
                "size": int(item.get("size", 0) or 0),
                "is_inline": bool(item.get("isInline", False)),
                "content_id": str(item.get("contentId", "") or "").strip("<>"),
            })

        return attachments
    except Exception:
        return None


def download_email_attachment_graph_result(client_id: str, refresh_token: str, message_id: str, attachment_id: str,
                                           proxy_url: str = None,
                                           fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    """使用 Graph API 下载邮件附件"""
    token_result = get_access_token_graph_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not token_result.get("success"):
        return {"success": False, "error": token_result.get("error")}

    access_token = token_result.get("access_token")
    headers = {
        "Authorization": f"Bearer {access_token}",
    }

    try:
        encoded_message_id = quote(str(message_id), safe='')
        encoded_attachment_id = quote(str(attachment_id), safe='')
        metadata_url = f"https://graph.microsoft.com/v1.0/me/messages/{encoded_message_id}/attachments/{encoded_attachment_id}"
        metadata_res = get_with_proxy_fallback(
            metadata_url,
            headers=headers,
            timeout=HTTP_REQUEST_TIMEOUT,
            proxy_url=proxy_url,
            fallback_proxy_urls=fallback_proxy_urls,
        )
        if metadata_res.status_code != 200:
            return {
                "success": False,
                "error": build_error_payload(
                    "ATTACHMENT_FETCH_FAILED",
                    "获取附件失败",
                    "GraphAPIError",
                    metadata_res.status_code,
                    get_response_details(metadata_res)
                )
            }

        metadata = metadata_res.json()
        raw_content = metadata.get("contentBytes")
        if raw_content:
            try:
                content = base64.b64decode(raw_content)
            except Exception as exc:
                return {
                    "success": False,
                    "error": build_error_payload(
                        "ATTACHMENT_DECODE_FAILED",
                        "解析附件内容失败",
                        type(exc).__name__,
                        500,
                        str(exc)
                    )
                }
        else:
            content_url = f"{metadata_url}/$value"
            content_res = get_with_proxy_fallback(
                content_url,
                headers=headers,
                timeout=HTTP_REQUEST_TIMEOUT,
                proxy_url=proxy_url,
                fallback_proxy_urls=fallback_proxy_urls,
            )
            if content_res.status_code != 200:
                return {
                    "success": False,
                    "error": build_error_payload(
                        "ATTACHMENT_FETCH_FAILED",
                        "获取附件失败",
                        "GraphAPIError",
                        content_res.status_code,
                        get_response_details(content_res)
                    )
                }
            content = content_res.content

        return {
            "success": True,
            "filename": sanitize_attachment_filename(metadata.get("name", ""), "attachment"),
            "content_type": metadata.get("contentType", "application/octet-stream") or "application/octet-stream",
            "content": content,
        }
    except Exception as exc:
        return {
            "success": False,
            "error": build_error_payload(
                "ATTACHMENT_FETCH_FAILED",
                "获取附件失败",
                type(exc).__name__,
                500,
                str(exc)
            )
        }


# ==================== IMAP 方式 ====================

IMAP_TOKEN_SCOPE = "https://outlook.office.com/IMAP.AccessAsUser.All offline_access"


def request_imap_token_response(client_id: str, refresh_token: str, proxy_url: str = None,
                                fallback_proxy_urls: Optional[List[str]] = None):
    return post_with_proxy_fallback(
        TOKEN_URL_IMAP,
        data={
            "client_id": client_id,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": IMAP_TOKEN_SCOPE
        },
        timeout=HTTP_REQUEST_TIMEOUT,
        proxy_url=proxy_url,
        fallback_proxy_urls=fallback_proxy_urls,
    )


def get_access_token_imap_result(client_id: str, refresh_token: str, proxy_url: str = None,
                                 fallback_proxy_urls: Optional[List[str]] = None,
                                 force_refresh: bool = False) -> Dict[str, Any]:
    """获取 IMAP access_token（含内存缓存与并发合并）"""
    def _fetch() -> Dict[str, Any]:
        try:
            res = request_imap_token_response(client_id, refresh_token, proxy_url, fallback_proxy_urls)

            if res.status_code != 200:
                details = get_response_details(res)
                return {
                    "success": False,
                    "error": build_error_payload(
                        "IMAP_TOKEN_FAILED",
                        "获取访问令牌失败",
                        "IMAPError",
                        res.status_code,
                        details
                    )
                }

            payload = res.json()
            access_token = payload.get("access_token")
            if not access_token:
                return {
                    "success": False,
                    "error": build_error_payload(
                        "IMAP_TOKEN_MISSING",
                        "获取访问令牌失败",
                        "IMAPError",
                        res.status_code,
                        payload
                    )
                }

            return {
                "success": True,
                "access_token": access_token,
                "expires_in": payload.get("expires_in"),
            }
        except Exception as exc:
            return {
                "success": False,
                "error": build_mail_fetch_error(
                    exc,
                    proxy_url,
                    '获取 IMAP 访问令牌',
                    legacy_code='IMAP_TOKEN_EXCEPTION',
                    legacy_message='获取访问令牌失败',
                    legacy_status=500,
                )
            }

    return _fetch_or_cache_access_token(
        'imap',
        client_id,
        refresh_token,
        proxy_url,
        fallback_proxy_urls,
        _fetch,
        force_refresh=force_refresh,
    )


def get_access_token_imap(client_id: str, refresh_token: str, proxy_url: str = None,
                          fallback_proxy_urls: Optional[List[str]] = None) -> Optional[str]:
    """获取 IMAP access_token"""
    result = get_access_token_imap_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if result.get("success"):
        return result.get("access_token")
    return None


def get_emails_imap(account: str, client_id: str, refresh_token: str, folder: str = 'inbox', skip: int = 0,
                    top: int = 20, proxy_url: str = None,
                    fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    """使用 IMAP 获取邮件列表（支持分页和文件夹选择）- 默认使用新版服务器"""
    return get_emails_imap_with_server(
        account,
        client_id,
        refresh_token,
        folder,
        skip,
        top,
        IMAP_SERVER_NEW,
        proxy_url,
        fallback_proxy_urls,
    )


_IMAP_RECENT_DETAIL_CACHE: Dict[tuple, tuple[float, Dict[str, Any]]] = {}
_IMAP_RECENT_DETAIL_CACHE_LOCK = threading.Lock()
_IMAP_RECENT_DETAIL_CACHE_TTL_SECONDS = 180.0
_IMAP_RECENT_DETAIL_CACHE_MAX_SIZE = 160
IMAP_LIST_FULL_PREVIEW_COUNT = 3
IMAP_LIST_FULL_FETCH_QUERY = '(FLAGS INTERNALDATE BODY.PEEK[])'
IMAP_LIST_HEADER_FETCH_QUERY = '(FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE)])'


def _build_imap_detail_cache_key(account: str, client_id: str, refresh_token: str,
                                 folder: str, message_id: str) -> tuple:
    token_hash = hashlib.sha256(str(refresh_token or '').encode('utf-8')).hexdigest()[:16]
    return (
        str(account or '').strip().lower(),
        str(client_id or '').strip(),
        token_hash,
        normalize_folder_name(folder or 'inbox'),
        str(message_id or '').strip(),
    )


def _cache_imap_email_detail(account: str, client_id: str, refresh_token: str,
                             folder: str, message_id: str, detail: Dict[str, Any]) -> None:
    if not account or not message_id or not isinstance(detail, dict):
        return
    key = _build_imap_detail_cache_key(account, client_id, refresh_token, folder, message_id)
    now = time.monotonic()
    with _IMAP_RECENT_DETAIL_CACHE_LOCK:
        _IMAP_RECENT_DETAIL_CACHE[key] = (now + _IMAP_RECENT_DETAIL_CACHE_TTL_SECONDS, detail)
        if len(_IMAP_RECENT_DETAIL_CACHE) > _IMAP_RECENT_DETAIL_CACHE_MAX_SIZE:
            expired = [k for k, (exp, _) in _IMAP_RECENT_DETAIL_CACHE.items() if exp <= now]
            for k in expired:
                _IMAP_RECENT_DETAIL_CACHE.pop(k, None)
            while len(_IMAP_RECENT_DETAIL_CACHE) > _IMAP_RECENT_DETAIL_CACHE_MAX_SIZE:
                oldest_key = next(iter(_IMAP_RECENT_DETAIL_CACHE))
                _IMAP_RECENT_DETAIL_CACHE.pop(oldest_key, None)


def _get_cached_imap_email_detail(account: str, client_id: str, refresh_token: str,
                                  folder: str, message_id: str) -> Optional[Dict[str, Any]]:
    key = _build_imap_detail_cache_key(account, client_id, refresh_token, folder, message_id)
    now = time.monotonic()
    with _IMAP_RECENT_DETAIL_CACHE_LOCK:
        entry = _IMAP_RECENT_DETAIL_CACHE.get(key)
        if not entry:
            return None
        expires_at, detail = entry
        if expires_at <= now:
            _IMAP_RECENT_DETAIL_CACHE.pop(key, None)
            return None
        return dict(detail)


def _parse_imap_batch_fetch_items(msg_data: Any) -> Dict[str, tuple[Any, bytes]]:
    """解析单次批量 IMAP FETCH 返回的多封 (msg_id -> (meta, raw_bytes)) 映射。"""
    parsed: Dict[str, tuple[Any, bytes]] = {}
    last_id: Optional[str] = None
    for entry in msg_data or []:
        if isinstance(entry, tuple) and len(entry) >= 2:
            meta, raw_bytes = entry[0], entry[1]
            if not isinstance(raw_bytes, (bytes, bytearray)):
                continue
            meta_text = (
                meta.decode('utf-8', errors='ignore')
                if isinstance(meta, (bytes, bytearray))
                else str(meta or '')
            )
            match = re.match(r'\s*(\d+)\b', meta_text)
            if not match:
                continue
            msg_id_str = match.group(1)
            last_id = msg_id_str
            parsed[msg_id_str] = (meta_text, bytes(raw_bytes))
        elif isinstance(entry, (bytes, bytearray)) and last_id and last_id in parsed:
            tail_text = entry.decode('utf-8', errors='ignore')
            if 'FLAGS' in tail_text.upper() or 'INTERNALDATE' in tail_text.upper():
                prev_meta, prev_bytes = parsed[last_id]
                parsed[last_id] = (f'{prev_meta} {tail_text}', prev_bytes)
    return parsed


def _build_outlook_imap_email_item(msg_id_str: str, fetch_meta: Any, raw_email: bytes,
                                   include_body_preview: bool = True,
                                   cache_detail_ctx: Optional[tuple] = None) -> Dict[str, Any]:
    internal_date = extract_imap_internaldate(fetch_meta)
    meta_text = (
        fetch_meta.decode('utf-8', errors='ignore')
        if isinstance(fetch_meta, (bytes, bytearray))
        else str(fetch_meta or '')
    )
    msg = email.message_from_bytes(raw_email)
    if include_body_preview and cache_detail_ctx:
        try:
            detail_obj = build_email_detail_from_message(msg, msg_id_str, internal_date)
            _cache_imap_email_detail(*cache_detail_ctx, msg_id_str, detail_obj)
        except Exception:
            pass
    item: Dict[str, Any] = {
        'id': msg_id_str,
        'subject': decode_header_value(msg.get("Subject", "无主题")),
        'from': decode_header_value(msg.get("From", "未知发件人")),
        'to': decode_header_value(msg.get("To", "")),
        'date': internal_date or msg.get("Date", "未知时间"),
        'id_mode': 'sequence',
        'body_preview': build_email_body_preview(msg) if include_body_preview else '',
    }
    if 'FLAGS' in meta_text.upper():
        item['is_read'] = '\\seen' in meta_text.lower()
    return item


def _fetch_imap_sequence_batch(connection, id_list: List[Any], query: str,
                               fallback_query: Optional[str] = None) -> Dict[str, tuple[Any, bytes]]:
    if not id_list:
        return {}
    seq_set = b','.join(
        mid if isinstance(mid, bytes) else str(mid).encode('ascii')
        for mid in id_list
    )
    for active_query in [q for q in (query, fallback_query) if q]:
        try:
            batch_status, batch_data = connection.fetch(seq_set, active_query)
            if batch_status == 'OK' and batch_data:
                parsed = _parse_imap_batch_fetch_items(batch_data)
                if parsed:
                    return parsed
        except Exception:
            continue

    fetched_map: Dict[str, tuple[Any, bytes]] = {}
    single_query = fallback_query or query
    for msg_id in id_list:
        try:
            status, msg_data = connection.fetch(msg_id, single_query)
            if status == 'OK' and msg_data:
                fetched_map.update(_parse_imap_batch_fetch_items(msg_data))
        except Exception:
            continue
    return fetched_map


def get_emails_imap_with_server(account: str, client_id: str, refresh_token: str, folder: str = 'inbox',
                                skip: int = 0, top: int = 20, server: str = IMAP_SERVER_NEW,
                                proxy_url: str = None,
                                fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    """使用 IMAP 获取邮件列表（最新 3 封完整拉取含摘要并预热详情缓存，其余仅拉取头部以大幅提速）"""
    token_result = get_access_token_imap_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not token_result.get("success"):
        return {"success": False, "error": token_result.get("error")}

    access_token = token_result.get("access_token")

    connection = None
    had_error = False
    try:
        connection = create_imap_connection(server, IMAP_PORT, proxy_url)
        auth_string = f"user={account}\1auth=Bearer {access_token}\1\1".encode('utf-8')
        connection.authenticate('XOAUTH2', lambda x: auth_string)

        selected_folder, folder_diagnostics = resolve_imap_folder(connection, 'outlook', folder, readonly=True)
        if not selected_folder:
            return {
                "success": False,
                "error": build_error_payload(
                    "EMAIL_FETCH_FAILED",
                    f"无法访问文件夹，请检查账号配置",
                    "IMAPSelectError",
                    500,
                    folder_diagnostics
                )
            }

        status, messages = connection.search(None, 'ALL')
        if status != 'OK':
            return {
                "success": False,
                "error": build_error_payload(
                    "EMAIL_FETCH_FAILED",
                    "获取邮件失败，请检查账号配置",
                    "IMAPSearchError",
                    500,
                    f"search status={status}"
                )
            }
        if not messages or not messages[0]:
            return {"success": True, "emails": []}

        message_ids = messages[0].split()
        # 计算分页范围
        total = len(message_ids)
        start_idx = max(0, total - skip - top)
        end_idx = total - skip

        if start_idx >= end_idx:
            return {"success": True, "emails": []}

        paged_ids = message_ids[start_idx:end_idx][::-1]  # 倒序，最新的在前

        head_count = IMAP_LIST_FULL_PREVIEW_COUNT if skip == 0 else 0
        head_ids = paged_ids[:head_count]
        tail_ids = paged_ids[head_count:]

        head_map = _fetch_imap_sequence_batch(
            connection,
            head_ids,
            IMAP_LIST_FULL_FETCH_QUERY,
            fallback_query='(INTERNALDATE RFC822)',
        )
        tail_map = _fetch_imap_sequence_batch(
            connection,
            tail_ids,
            IMAP_LIST_HEADER_FETCH_QUERY,
            fallback_query='(INTERNALDATE BODY.PEEK[HEADER])',
        )

        detail_cache_ctx = (account, client_id, refresh_token, folder)
        emails = []
        for msg_id in head_ids:
            msg_id_str = msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)
            fetched = head_map.get(msg_id_str)
            if not fetched:
                continue
            try:
                emails.append(
                    _build_outlook_imap_email_item(
                        msg_id_str,
                        fetched[0],
                        fetched[1],
                        include_body_preview=True,
                        cache_detail_ctx=detail_cache_ctx,
                    )
                )
            except Exception:
                continue

        for msg_id in tail_ids:
            msg_id_str = msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)
            fetched = tail_map.get(msg_id_str)
            if not fetched:
                continue
            try:
                emails.append(
                    _build_outlook_imap_email_item(
                        msg_id_str,
                        fetched[0],
                        fetched[1],
                        include_body_preview=False,
                    )
                )
            except Exception:
                continue

        emails.sort(key=lambda item: parse_email_datetime(item.get('date')) or datetime.min, reverse=True)
        return {"success": True, "emails": emails}
    except Exception as exc:
        had_error = True
        return {
            "success": False,
            "error": build_mail_fetch_error(
                exc,
                proxy_url,
                '获取邮件',
                legacy_code='EMAIL_FETCH_FAILED',
                legacy_message='获取邮件失败，请检查账号配置',
                legacy_status=500,
            )
        }
    finally:
        close_imap_connection(connection, had_error=had_error)


def get_raw_email_imap(account: str, client_id: str, refresh_token: str, message_id: str,
                       folder: str = 'inbox', proxy_url: str = None,
                       fallback_proxy_urls: Optional[List[str]] = None) -> Optional[bytes]:
    """使用 Outlook IMAP 获取原始 MIME 邮件源码。"""
    access_token = get_access_token_imap(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not access_token:
        return None

    connection = None
    try:
        connection = create_imap_connection(IMAP_SERVER_NEW, IMAP_PORT, proxy_url)
        auth_string = f"user={account}\1auth=Bearer {access_token}\1\1".encode('utf-8')
        connection.authenticate('XOAUTH2', lambda x: auth_string)

        selected_folder, _ = resolve_imap_folder(connection, 'outlook', folder, readonly=True)
        if not selected_folder:
            return None

        safe_msg_id = validate_imap_message_id(message_id)
        status, msg_data = connection.fetch(safe_msg_id.encode('ascii'), '(RFC822)')
        if status != 'OK' or not msg_data or not msg_data[0]:
            return None
        return msg_data[0][1]
    except Exception:
        return None
    finally:
        if connection:
            try:
                connection.logout()
            except Exception:
                pass


EMAIL_DETAIL_IMAP_MAX_ATTEMPTS = 2
EMAIL_DETAIL_IMAP_RETRY_DELAY_SECONDS = 0.4


def is_retryable_email_detail_error(error_payload: Any) -> bool:
    """仅对代理/网络/超时等传输类错误允许详情重试。"""
    if not isinstance(error_payload, dict):
        return False
    if error_payload.get('retryable') is True:
        return True
    if str(error_payload.get('category') or '').strip().lower() in {'proxy', 'network'}:
        return True

    reason_code = str(error_payload.get('reason_code') or '').strip()
    if reason_code in {
        'MAIL_PROXY_FAILED',
        'MAIL_NETWORK_TIMEOUT',
        'MAIL_TLS_FAILED',
        'MAIL_NETWORK_FAILED',
    }:
        return True

    code = str(error_payload.get('code') or '').strip()
    if code in {'IMAP_CONNECT_FAILED', 'EMAIL_DETAIL_CONNECT_FAILED'}:
        return True

    error_type = str(error_payload.get('type') or '').strip()
    return error_type in {
        'ProxyError',
        'ConnectionError',
        'ConnectTimeout',
        'ReadTimeout',
        'Timeout',
        'TimeoutError',
        'SSLError',
        'OSError',
        'socket.timeout',
        'gaierror',
    }


def annotate_email_detail_retry(error_payload: Any, attempts: int, retried: bool) -> Any:
    if not isinstance(error_payload, dict):
        return error_payload
    annotated = dict(error_payload)
    annotated['attempts'] = attempts
    annotated['retried'] = bool(retried)
    return annotated


def _get_email_detail_imap_result_once(account: str, client_id: str, refresh_token: str, message_id: str,
                                       folder: str = 'inbox', proxy_url: str = None,
                                       fallback_proxy_urls: Optional[List[str]] = None,
                                       preferred_id_mode: str = 'uid') -> Dict[str, Any]:
    """单次 IMAP 详情获取（不含重试；优先命中列表刚拉取的近期详情缓存）。"""
    cached_detail = _get_cached_imap_email_detail(account, client_id, refresh_token, folder, message_id)
    if cached_detail:
        return {'success': True, 'email': cached_detail}

    token_result = get_access_token_imap_result(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not token_result.get('success'):
        return {'success': False, 'error': token_result.get('error')}

    access_token = token_result.get('access_token')
    connection = None
    try:
        connection = create_imap_connection(IMAP_SERVER_NEW, IMAP_PORT, proxy_url)
        auth_string = f"user={account}\1auth=Bearer {access_token}\1\1".encode('utf-8')
        try:
            connection.authenticate('XOAUTH2', lambda x: auth_string)
        except imaplib.IMAP4.error as exc:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_AUTH_FAILED',
                    sanitize_error_details(str(exc)) or 'IMAP 认证失败',
                    'IMAPAuthError',
                    401,
                    '',
                ),
            }

        selected_folder, folder_diagnostics = resolve_imap_folder(
            connection, 'outlook', folder, readonly=True
        )
        if not selected_folder:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_FOLDER_NOT_FOUND',
                    'IMAP 文件夹不存在或无权访问',
                    'IMAPSelectError',
                    400,
                    folder_diagnostics,
                ),
            }

        preferred_mode = str(preferred_id_mode or 'uid').strip().lower()
        if preferred_mode not in {'uid', 'sequence'}:
            preferred_mode = 'uid'
        status, msg_data, _fetch_mode, _fetch_attempts = fetch_imap_message(
            connection,
            message_id,
            '(RFC822)',
            preferred_mode=preferred_mode
        )
        if status != 'OK' or not msg_data:
            return {
                'success': False,
                'error': build_error_payload(
                    'EMAIL_DETAIL_FETCH_FAILED',
                    '获取邮件详情失败',
                    'IMAPFetchError',
                    502,
                    {
                        'status': status,
                        'folder': selected_folder,
                        'message_id': str(message_id),
                        'preferred_id_mode': preferred_mode,
                        'fetch_attempts': (_fetch_attempts or [])[:10],
                    },
                ),
            }

        raw_email, fetch_response_text = parse_imap_fetch_response(msg_data)
        if not raw_email:
            return {
                'success': False,
                'error': build_error_payload(
                    'EMAIL_DETAIL_FETCH_FAILED',
                    '获取邮件详情失败',
                    'IMAPFetchError',
                    502,
                    {
                        'folder': selected_folder,
                        'message_id': str(message_id),
                        'preferred_id_mode': preferred_mode,
                        'fetch_attempts': (_fetch_attempts or [])[:10],
                    },
                ),
            }
        msg = email.message_from_bytes(raw_email)
        return {
            'success': True,
            'email': build_email_detail_from_message(
                msg,
                str(message_id),
                extract_imap_internaldate(fetch_response_text)
            ),
        }
    except Exception as exc:
        return {
            'success': False,
            'error': build_mail_fetch_error(
                exc,
                proxy_url,
                '获取邮件详情',
                legacy_code='EMAIL_DETAIL_FETCH_FAILED',
                legacy_message='获取邮件详情失败',
                legacy_status=500,
            ),
        }
    finally:
        if connection:
            try:
                connection.logout()
            except Exception:
                pass


def get_email_detail_imap_result(account: str, client_id: str, refresh_token: str, message_id: str,
                                 folder: str = 'inbox', proxy_url: str = None,
                                 fallback_proxy_urls: Optional[List[str]] = None,
                                 preferred_id_mode: str = 'uid') -> Dict[str, Any]:
    """使用 IMAP 获取邮件详情（包含结构化错误；传输类失败会有限重试一次）。"""
    max_attempts = max(1, int(EMAIL_DETAIL_IMAP_MAX_ATTEMPTS or 1))
    last_result: Dict[str, Any] = {'success': False, 'error': '获取邮件详情失败'}
    attempt = 0

    for attempt in range(1, max_attempts + 1):
        result = _get_email_detail_imap_result_once(
            account,
            client_id,
            refresh_token,
            message_id,
            folder,
            proxy_url,
            fallback_proxy_urls,
            preferred_id_mode,
        )
        if result.get('success'):
            if attempt > 1:
                result = dict(result)
                result['retried'] = True
                result['attempts'] = attempt
            return result

        last_result = result
        error_payload = result.get('error')
        if attempt >= max_attempts or not is_retryable_email_detail_error(error_payload):
            break
        time.sleep(EMAIL_DETAIL_IMAP_RETRY_DELAY_SECONDS)

    if isinstance(last_result, dict) and last_result.get('error') is not None:
        annotated = dict(last_result)
        # attempt 记录实际执行次数；不可重试失败为 1，重试后仍失败为 max_attempts
        annotated['error'] = annotate_email_detail_retry(
            last_result.get('error'),
            max(1, attempt),
            bool(attempt > 1),
        )
        return annotated
    return last_result


def get_email_detail_imap(account: str, client_id: str, refresh_token: str, message_id: str,
                          folder: str = 'inbox', proxy_url: str = None,
                          fallback_proxy_urls: Optional[List[str]] = None,
                          preferred_id_mode: str = 'uid') -> Optional[Dict]:
    """使用 IMAP 获取邮件详情"""
    result = get_email_detail_imap_result(
        account,
        client_id,
        refresh_token,
        message_id,
        folder,
        proxy_url,
        fallback_proxy_urls,
        preferred_id_mode,
    )
    if result.get('success'):
        return result.get('email')
    return None


# ==================== 登录验证 ====================

def extract_imap_internaldate(fetch_metadata: Any) -> str:
    if isinstance(fetch_metadata, (bytes, bytearray)):
        metadata_text = fetch_metadata.decode('utf-8', errors='ignore')
    else:
        metadata_text = str(fetch_metadata or '')

    match = re.search(r'INTERNALDATE "([^"]+)"', metadata_text)
    if not match:
        return ''
    return match.group(1).strip()


def strip_html_content(html_text: str) -> str:
    if not html_text:
        return ''
    text = re.sub(r'(?is)<head.*?>.*?</head>', ' ', html_text)
    text = re.sub(r'(?is)<script.*?>.*?</script>', ' ', text)
    text = re.sub(r'(?is)<style.*?>.*?</style>', ' ', text)
    text = re.sub(r'(?s)<!--.*?-->', ' ', text)
    text = re.sub(r'(?s)<[^>]+>', ' ', text)
    text = html.unescape(text)
    text = re.sub(r'[\u200b-\u200f\u202a-\u202e\ufeff\u00ad\u034f\u200c\u200d]+', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def build_email_body_preview(msg, max_length: int = 260) -> str:
    """从 MIME 邮件构建纯文本列表预览，避免 HTML 源码截断正文导致验证码识别失效。"""
    body_text, body_html = extract_text_and_html(msg)
    plain_candidate = re.sub(r'[\u200b-\u200f\u202a-\u202e\ufeff\u00ad\u034f\u200c\u200d]+', ' ', body_text or '')
    plain_candidate = re.sub(r'\s+', ' ', plain_candidate).strip()
    if plain_candidate and re.search(r'(?i)<(?:!doctype|html|head|body|table|div|p|br|meta|style)\b', plain_candidate):
        plain_candidate = strip_html_content(plain_candidate)
    preview_source = plain_candidate or strip_html_content(body_html)
    if not preview_source:
        fallback_raw = get_email_body(msg)
        preview_source = (
            strip_html_content(fallback_raw)
            if '<' in fallback_raw
            else re.sub(r'\s+', ' ', fallback_raw).strip()
        )
    if len(preview_source) > max_length:
        return preview_source[:max_length] + '...'
    return preview_source


def extract_text_and_html(msg) -> tuple[str, str]:
    text_part = ''
    html_part = ''

    def decode_part(part) -> str:
        try:
            payload = part.get_payload(decode=True)
            charset = part.get_content_charset() or 'utf-8'
            if isinstance(payload, (bytes, bytearray)):
                return payload.decode(charset, errors='replace')
            return str(payload) if payload is not None else ''
        except Exception:
            try:
                return str(part.get_payload())
            except Exception:
                return ''

    if msg.is_multipart():
        for part in msg.walk():
            disposition = str(part.get('Content-Disposition', '') or '').lower()
            if 'attachment' in disposition:
                continue
            content_type = (part.get_content_type() or '').lower()
            if content_type == 'text/plain' and not text_part:
                text_part = decode_part(part)
            elif content_type == 'text/html' and not html_part:
                html_part = decode_part(part)
            if text_part and html_part:
                break
    else:
        content_type = (msg.get_content_type() or '').lower()
        if content_type == 'text/html':
            html_part = decode_part(msg)
        else:
            text_part = decode_part(msg)

    return text_part or '', html_part or ''


def sanitize_attachment_filename(filename: str, fallback: str = 'attachment') -> str:
    decoded = decode_header_value(filename or '').strip()
    if not decoded:
        return fallback

    cleaned = re.sub(r'[\r\n]+', ' ', decoded).strip()
    cleaned = cleaned.replace('/', '_').replace('\\', '_')
    return cleaned or fallback


def extract_message_attachments(msg, include_content: bool = False) -> List[Dict[str, Any]]:
    attachments: List[Dict[str, Any]] = []
    attachment_number = 0

    if not msg.is_multipart():
        return attachments

    for part in msg.walk():
        if part.is_multipart():
            continue

        disposition = str(part.get('Content-Disposition', '') or '').lower()
        filename = part.get_filename()
        has_filename = bool(filename)
        is_attachment = 'attachment' in disposition
        is_inline = 'inline' in disposition

        if not (is_attachment or is_inline or has_filename):
            continue

        attachment_number += 1
        payload = part.get_payload(decode=True) or b''
        item = {
            'id': f'attachment-{attachment_number}',
            'name': sanitize_attachment_filename(filename or '', f'attachment-{attachment_number}'),
            'content_type': (part.get_content_type() or 'application/octet-stream').lower(),
            'size': len(payload),
            'is_inline': bool(is_inline and not is_attachment),
            'content_id': str(part.get('Content-ID', '') or '').strip('<>'),
        }
        if include_content:
            item['content'] = payload
        attachments.append(item)

    return attachments


def get_message_attachment_by_id(msg, attachment_id: str) -> Optional[Dict[str, Any]]:
    for attachment in extract_message_attachments(msg, include_content=True):
        if attachment.get('id') == attachment_id:
            return attachment
    return None


def get_raw_email_imap_generic(email_addr: str, imap_password: str, imap_host: str,
                               imap_port: int, message_id: str, folder: str = 'inbox',
                               provider: str = 'custom', proxy_url: str = '') -> Optional[bytes]:
    """使用通用 IMAP 获取原始 MIME 邮件源码。"""
    if not message_id:
        return None

    connection = None
    try:
        connection = create_imap_connection(imap_host, imap_port, proxy_url)
        login_imap_with_client_identity(
            connection, email_addr, imap_password, provider, imap_host
        )
        selected_folder, _folder_diagnostics = resolve_imap_folder(connection, provider, folder, readonly=True)
        if not selected_folder:
            return None

        status, msg_data, _fetch_mode, _fetch_attempts = fetch_imap_message(
            connection,
            str(message_id),
            '(RFC822)',
            preferred_mode='uid'
        )
        if status != 'OK' or not msg_data or not msg_data[0]:
            return None
        return msg_data[0][1]
    except Exception:
        return None
    finally:
        if connection:
            try:
                connection.logout()
            except Exception:
                pass


def sanitize_mail_date_value(raw_date: Any) -> str:
    """清洗未解析成功的邮件 Date 头，防止畸形头部携带 HTML/控制字符。"""
    text = str(raw_date or '').strip()
    if not text:
        return ''
    parsed = parse_mail_datetime(text)
    if parsed is not None:
        return parsed.isoformat()
    cleaned = re.sub(r'[\x00-\x1f\x7f<>"\'`]', '', text).strip()
    return cleaned[:128]


def build_email_detail_from_message(msg, message_id: str, date_value: str = '') -> Dict[str, Any]:
    body_text, body_html = extract_text_and_html(msg)
    return {
        'id': str(message_id),
        'subject': decode_header_value(msg.get('Subject', '无主题')),
        'from': decode_header_value(msg.get('From', '未知发件人')),
        'to': decode_header_value(msg.get('To', '')),
        'cc': decode_header_value(msg.get('Cc', '')),
        'date': sanitize_mail_date_value(date_value or msg.get('Date', '')),
        'body': body_html or body_text,
        'body_type': 'html' if body_html else 'text',
        'attachments': extract_message_attachments(msg),
    }


def has_message_attachments(msg) -> bool:
    return len(extract_message_attachments(msg)) > 0


_IMAP_TIMEOUT_OVERRIDE = threading.local()


def get_effective_imap_timeout() -> float:
    override = getattr(_IMAP_TIMEOUT_OVERRIDE, 'timeout', None)
    if override is not None:
        try:
            value = float(override)
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return float(IMAP_TIMEOUT)


@contextmanager
def imap_timeout_scope(timeout_seconds: Optional[float]):
    previous = getattr(_IMAP_TIMEOUT_OVERRIDE, 'timeout', None)
    _IMAP_TIMEOUT_OVERRIDE.timeout = timeout_seconds
    try:
        yield
    finally:
        if previous is None:
            if hasattr(_IMAP_TIMEOUT_OVERRIDE, 'timeout'):
                delattr(_IMAP_TIMEOUT_OVERRIDE, 'timeout')
        else:
            _IMAP_TIMEOUT_OVERRIDE.timeout = previous


def close_imap_connection(connection: Any, *, had_error: bool = False) -> None:
    """安全关闭 IMAP 连接：异常/超时连接直接 shutdown，避免 logout 在死连接上再卡一个完整超时周期。"""
    if not connection:
        return
    if had_error:
        try:
            connection.shutdown()
            return
        except Exception:
            pass
    try:
        sock = getattr(connection, 'sock', None)
        if sock is not None and hasattr(sock, 'settimeout'):
            sock.settimeout(2.0)
    except Exception:
        pass
    try:
        connection.logout()
    except Exception:
        try:
            connection.shutdown()
        except Exception:
            pass


def create_imap_connection(imap_host: str, imap_port: int = 993, proxy_url: str = ''):
    host = (imap_host or '').strip()
    port = int(imap_port or 993)
    if not host:
        raise ValueError('IMAP host 不能为空')
    validate_outbound_host(host, 'IMAP 服务器地址')
    timeout = get_effective_imap_timeout()
    ssl_context = create_mail_ssl_context()
    if proxy_url and proxy_url not in (DIRECT_PROXY_SENTINEL, 'direct'):
        validate_proxy_url_outbound(proxy_url, 'IMAP 代理地址')
        return ProxyIMAP4SSL(
            host, port, proxy_url=proxy_url, ssl_context=ssl_context, timeout=timeout
        )
    log_outbound_proxy_usage('IMAP socket', '')
    return imaplib.IMAP4_SSL(host, port, timeout=timeout, ssl_context=ssl_context)


def create_pop3_connection(pop3_host: str, pop3_port: int = 995, proxy_url: str = ''):
    host = (pop3_host or '').strip()
    port = int(pop3_port or 995)
    if not host:
        raise ValueError('POP3 host 不能为空')
    validate_outbound_host(host, 'POP3 服务器地址')
    ssl_context = create_mail_ssl_context()
    if proxy_url and proxy_url not in (DIRECT_PROXY_SENTINEL, 'direct'):
        validate_proxy_url_outbound(proxy_url, 'POP3 代理地址')
        return ProxyPOP3SSL(
            host, port, proxy_url=proxy_url, context=ssl_context, timeout=IMAP_TIMEOUT
        )
    log_outbound_proxy_usage('POP3 socket', '')
    return poplib.POP3_SSL(host, port, timeout=IMAP_TIMEOUT, context=ssl_context)


def pop3_response_text(response: Any) -> str:
    if isinstance(response, (bytes, bytearray, memoryview)):
        return bytes(response).decode('utf-8', errors='replace')
    return str(response or '')


def pop3_long_response_lines(response: Any) -> List[Any]:
    if isinstance(response, tuple):
        for item in response:
            if isinstance(item, (list, tuple)):
                return list(item)
        return []
    if isinstance(response, (list, tuple)):
        return list(response)
    return []


def parse_pop3_numbered_lines(lines: Any) -> List[tuple[int, List[str]]]:
    parsed: List[tuple[int, List[str]]] = []
    for line in lines or []:
        parts = pop3_response_text(line).strip().split()
        if not parts or not parts[0].isdigit():
            continue
        parsed.append((int(parts[0]), parts[1:]))
    return parsed


def list_pop3_message_refs(mail) -> List[Dict[str, Any]]:
    """返回 POP3 邮件编号和 UIDL；UIDL 不可用时退回服务器邮件编号。"""
    uidl_by_number: Dict[int, str] = {}
    try:
        uidl_response = mail.uidl()
        for number, values in parse_pop3_numbered_lines(pop3_long_response_lines(uidl_response)):
            if values:
                uidl_by_number[number] = values[0]
    except Exception:
        uidl_by_number = {}

    numbers = set(uidl_by_number)
    if not numbers:
        list_response = mail.list()
        numbers = {number for number, _values in parse_pop3_numbered_lines(
            pop3_long_response_lines(list_response)
        )}

    return [
        {
            'number': number,
            'id': uidl_by_number.get(number, str(number)),
            'id_mode': 'uidl' if number in uidl_by_number else 'number',
        }
        for number in sorted(numbers)
    ]


def resolve_pop3_message_ref(mail, message_id: str) -> Optional[Dict[str, Any]]:
    requested_id = str(message_id or '').strip()
    if not requested_id:
        return None
    refs = list_pop3_message_refs(mail)
    for ref in refs:
        if requested_id == str(ref.get('id') or ''):
            return ref
    if requested_id.isdigit():
        requested_number = int(requested_id)
        for ref in refs:
            if int(ref.get('number') or 0) == requested_number:
                return ref
    return None


def retrieve_pop3_message(mail, message_number: int) -> bytes:
    response = mail.retr(int(message_number))
    response_text = pop3_response_text(response[0] if isinstance(response, tuple) and response else response)
    if response_text.startswith('-ERR'):
        raise poplib.error_proto(response_text)
    lines = pop3_long_response_lines(response)
    payload = [
        bytes(line) if isinstance(line, (bytearray, memoryview))
        else line if isinstance(line, bytes)
        else str(line).encode('utf-8', errors='replace')
        for line in lines
    ]
    return b'\r\n'.join(payload) + (b'\r\n' if payload else b'')


def login_pop3(mail, email_addr: str, pop3_password: str) -> None:
    mail.user(email_addr)
    mail.pass_(pop3_password)


def close_pop3_connection(mail, rollback: bool = False) -> bool:
    if not mail:
        return True
    close_succeeded = True
    if rollback and hasattr(mail, 'rset'):
        try:
            mail.rset()
        except Exception:
            close_succeeded = False
    try:
        if hasattr(mail, 'quit'):
            mail.quit()
        elif hasattr(mail, 'close'):
            mail.close()
    except Exception:
        close_succeeded = False
        try:
            if hasattr(mail, 'close'):
                mail.close()
        except Exception:
            pass
    return close_succeeded


def normalize_pop3_auth_error(provider: str, pop3_host: str, raw_message: str) -> str:
    message = sanitize_error_details(str(raw_message or '')).strip()
    if (provider or '').strip().lower() in {'126', '163'}:
        return '网易邮箱 POP3 登录失败，请在网页端开启 POP3 并使用客户端授权码；若仍失败，请检查当前网络或服务器 IP 是否被风控'
    return message or 'POP3 认证失败，请检查邮箱地址、客户端授权码和服务器配置'


def build_pop3_auth_error(provider: str, pop3_host: str, exc: Exception) -> Dict[str, Any]:
    return build_error_payload(
        'POP3_AUTH_FAILED',
        normalize_pop3_auth_error(provider, pop3_host, str(exc)),
        'POP3AuthError',
        401,
        '',
    )


def build_pop3_unsupported_error(message: str = 'POP3 不支持此操作') -> Dict[str, Any]:
    return build_error_payload(
        'POP3_UNSUPPORTED',
        message,
        'POP3UnsupportedError',
        400,
        '',
    )


def get_raw_email_pop3(email_addr: str, pop3_password: str, pop3_host: str,
                       pop3_port: int, message_id: str, folder: str = 'inbox',
                       proxy_url: str = '') -> Optional[bytes]:
    if not message_id or str(folder or 'inbox').strip().lower() not in {'inbox', 'all'}:
        return None

    mail = None
    try:
        mail = create_pop3_connection(pop3_host, pop3_port, proxy_url)
        login_pop3(mail, email_addr, pop3_password)
        message_ref = resolve_pop3_message_ref(mail, message_id)
        if not message_ref:
            return None
        return retrieve_pop3_message(mail, message_ref['number'])
    except Exception:
        return None
    finally:
        close_pop3_connection(mail)


def get_emails_pop3(email_addr: str, pop3_password: str, pop3_host: str,
                    pop3_port: int = 995, folder: str = 'inbox',
                    provider: str = '163', skip: int = 0, top: int = 20,
                    proxy_url: str = '') -> Dict[str, Any]:
    folder_name = str(folder or 'inbox').strip().lower()
    if folder_name not in {'inbox', 'all'}:
        return {
            'success': False,
            'error': build_pop3_unsupported_error('POP3 只支持收件箱'),
            'error_code': 'POP3_FOLDER_UNSUPPORTED',
        }

    mail = None
    try:
        skip = max(0, int(skip or 0))
        top = max(1, int(top or 20))
        mail = create_pop3_connection(pop3_host, pop3_port, proxy_url)
        try:
            login_pop3(mail, email_addr, pop3_password)
        except poplib.error_proto as exc:
            return {
                'success': False,
                'error': build_pop3_auth_error(provider, pop3_host, exc),
                'error_code': 'POP3_AUTH_FAILED',
            }

        refs = list_pop3_message_refs(mail)
        total = len(refs)
        start_idx = max(0, total - skip - top)
        end_idx = total - skip
        if start_idx >= end_idx:
            return {
                'success': True,
                'emails': [],
                'method': 'POP3',
                'has_more': False,
                'folder': 'inbox',
            }

        emails_data: List[Dict[str, Any]] = []
        for ref in refs[start_idx:end_idx][::-1]:
            try:
                raw_email = retrieve_pop3_message(mail, ref['number'])
                msg = email.message_from_bytes(raw_email)
                preview = build_email_body_preview(msg)
                emails_data.append({
                    'id': str(ref['id']),
                    'subject': decode_header_value(msg.get('Subject', '无主题')),
                    'from': decode_header_value(msg.get('From', '未知')),
                    'to': decode_header_value(msg.get('To', '')),
                    'date': sanitize_mail_date_value(msg.get('Date', '')),
                    'id_mode': ref['id_mode'],
                    'is_read': None,
                    'read_state_available': False,
                    'has_attachments': has_message_attachments(msg),
                    'body_preview': preview,
                    'folder': 'inbox',
                })
            except Exception:
                continue

        emails_data.sort(key=lambda item: parse_email_datetime(item.get('date')) or datetime.min, reverse=True)
        return {
            'success': True,
            'emails': emails_data,
            'method': 'POP3',
            'has_more': start_idx > 0,
            'folder': 'inbox',
        }
    except Exception as exc:
        return {
            'success': False,
            'error': build_mail_fetch_error(
                exc,
                proxy_url,
                '获取 POP3 邮件',
                legacy_code='POP3_CONNECT_FAILED',
                legacy_message=sanitize_error_details(str(exc)) or 'POP3 连接失败',
                legacy_type='POP3ConnectError',
                legacy_status=502,
            ),
            'error_code': 'POP3_CONNECT_FAILED',
        }
    finally:
        close_pop3_connection(mail)


def get_email_detail_pop3_result(email_addr: str, pop3_password: str, pop3_host: str,
                                 pop3_port: int = 995, message_id: str = '',
                                 folder: str = 'inbox', provider: str = '163',
                                 proxy_url: str = '') -> Dict[str, Any]:
    if not message_id:
        return {'success': False, 'error': build_error_payload('EMAIL_DETAIL_INVALID', 'message_id 不能为空', 'ValidationError', 400, '')}
    if str(folder or 'inbox').strip().lower() not in {'inbox', 'all'}:
        return {'success': False, 'error': build_pop3_unsupported_error('POP3 只支持收件箱')}

    mail = None
    try:
        mail = create_pop3_connection(pop3_host, pop3_port, proxy_url)
        try:
            login_pop3(mail, email_addr, pop3_password)
        except poplib.error_proto as exc:
            return {
                'success': False,
                'error': build_pop3_auth_error(provider, pop3_host, exc),
            }

        message_ref = resolve_pop3_message_ref(mail, message_id)
        if not message_ref:
            return {
                'success': False,
                'error': build_error_payload('EMAIL_DETAIL_NOT_FOUND', 'POP3 邮件不存在或已被删除', 'NotFoundError', 404, {'message_id': str(message_id)}),
            }
        msg = email.message_from_bytes(retrieve_pop3_message(mail, message_ref['number']))
        detail = build_email_detail_from_message(msg, str(message_ref['id']))
        detail['read_state_available'] = False
        detail['folder'] = 'inbox'
        detail['id_mode'] = message_ref['id_mode']
        return {'success': True, 'email': detail, 'method': 'POP3'}
    except Exception as exc:
        return {
            'success': False,
            'error': build_error_payload(
                'POP3_CONNECT_FAILED',
                sanitize_error_details(str(exc)) or 'POP3 连接失败',
                'POP3ConnectError',
                502,
                '',
            ),
        }
    finally:
        close_pop3_connection(mail)


def download_email_attachment_pop3_result(email_addr: str, pop3_password: str, pop3_host: str,
                                          pop3_port: int = 995, message_id: str = '',
                                          attachment_id: str = '', folder: str = 'inbox',
                                          provider: str = '163', proxy_url: str = '') -> Dict[str, Any]:
    if not message_id or not attachment_id:
        return {'success': False, 'error': build_error_payload('ATTACHMENT_INVALID', '附件参数不完整', 'ValidationError', 400, '')}
    if str(folder or 'inbox').strip().lower() not in {'inbox', 'all'}:
        return {'success': False, 'error': build_pop3_unsupported_error('POP3 只支持收件箱')}

    mail = None
    try:
        mail = create_pop3_connection(pop3_host, pop3_port, proxy_url)
        try:
            login_pop3(mail, email_addr, pop3_password)
        except poplib.error_proto as exc:
            return {'success': False, 'error': build_pop3_auth_error(provider, pop3_host, exc)}
        message_ref = resolve_pop3_message_ref(mail, message_id)
        if not message_ref:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_FETCH_FAILED',
                    'POP3 邮件不存在或已被删除',
                    'NotFoundError',
                    404,
                    '',
                ),
            }
        msg = email.message_from_bytes(retrieve_pop3_message(mail, message_ref['number']))
        attachment = get_message_attachment_by_id(msg, attachment_id)
        if not attachment:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_NOT_FOUND',
                    '附件不存在',
                    'NotFoundError',
                    404,
                    {'attachment_id': attachment_id},
                ),
            }
        return {
            'success': True,
            'filename': attachment.get('name', 'attachment'),
            'content_type': attachment.get('content_type', 'application/octet-stream'),
            'content': attachment.get('content', b''),
        }
    except poplib.error_proto as exc:
        return {'success': False, 'error': build_pop3_auth_error(provider, pop3_host, exc)}
    except Exception as exc:
        return {
            'success': False,
            'error': build_error_payload(
                'POP3_CONNECT_FAILED',
                sanitize_error_details(str(exc)) or 'POP3 连接失败',
                'POP3ConnectError',
                502,
                '',
            ),
        }
    finally:
        close_pop3_connection(mail)


def mark_emails_read_pop3_result(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(items or [])
    unsupported_error = build_pop3_unsupported_error('POP3 协议不提供标记已读功能')
    errors = [
        {'id': str(item.get('id') or ''), 'error': unsupported_error}
        for item in items or []
    ]
    return {
        'success': False,
        'success_count': 0,
        'failed_count': total,
        'updated_ids': [],
        'errors': errors or [unsupported_error],
        'error': unsupported_error,
    }


def delete_emails_pop3_result(email_addr: str, pop3_password: str, pop3_host: str,
                              items: List[Dict[str, Any]], pop3_port: int = 995,
                              provider: str = '163', proxy_url: str = '') -> Dict[str, Any]:
    mail = None
    rollback = False
    success_count = 0
    deleted_ids: List[str] = []
    errors: List[Any] = []
    try:
        mail = create_pop3_connection(pop3_host, pop3_port, proxy_url)
        try:
            login_pop3(mail, email_addr, pop3_password)
        except poplib.error_proto as exc:
            error = build_pop3_auth_error(provider, pop3_host, exc)
            return {
                'success': False,
                'success_count': 0,
                'failed_count': len(items or []),
                'deleted_ids': [],
                'updated_ids': [],
                'errors': [{'id': str(item.get('id') or ''), 'error': error} for item in items or []],
                'error': error,
            }

        refs = list_pop3_message_refs(mail)
        refs_by_id = {str(ref['id']): ref for ref in refs}
        refs_by_number = {str(ref['number']): ref for ref in refs}
        for item in items or []:
            message_id = str(item.get('id') or '').strip()
            folder = str(item.get('folder') or 'inbox').strip().lower()
            if folder not in {'inbox', 'all'}:
                errors.append({'id': message_id, 'error': build_pop3_unsupported_error('POP3 只支持收件箱')})
                continue
            ref = refs_by_id.get(message_id) or refs_by_number.get(message_id)
            if not ref:
                errors.append({
                    'id': message_id,
                    'error': build_error_payload('EMAIL_DELETE_NOT_FOUND', 'POP3 邮件不存在或已被删除', 'NotFoundError', 404, {'message_id': message_id}),
                })
                continue
            try:
                response = mail.dele(int(ref['number']))
                if pop3_response_text(response).startswith('-ERR'):
                    raise poplib.error_proto(pop3_response_text(response))
                success_count += 1
                deleted_ids.append(message_id)
            except Exception as exc:
                errors.append({
                    'id': message_id,
                    'error': build_error_payload('EMAIL_DELETE_FAILED', '删除 POP3 邮件失败', 'POP3DeleteError', 502, sanitize_error_details(str(exc))),
                })

        if success_count == 0:
            close_pop3_connection(mail, rollback=True)
            mail = None
            return {
                'success': False,
                'success_count': 0,
                'failed_count': len(items or []),
                'deleted_ids': [],
                'updated_ids': [],
                'errors': errors,
            }

        committed = close_pop3_connection(mail)
        mail = None
        if not committed:
            commit_error = build_error_payload(
                'POP3_DELETE_COMMIT_FAILED',
                'POP3 删除操作未能提交，请重新检查邮件状态',
                'POP3CommitError',
                502,
                '',
            )
            return {
                'success': False,
                'success_count': 0,
                'failed_count': len(items or []),
                'deleted_ids': [],
                'updated_ids': [],
                'errors': errors + [{'id': '', 'error': commit_error}],
                'error': commit_error,
            }

        failed_count = len(items or []) - success_count
        return {
            'success': failed_count == 0,
            'success_count': success_count,
            'failed_count': failed_count,
            'deleted_ids': deleted_ids,
            'updated_ids': [],
            'errors': errors,
        }
    except poplib.error_proto as exc:
        rollback = True
        error = build_pop3_auth_error(provider, pop3_host, exc)
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'deleted_ids': [],
            'updated_ids': [],
            'errors': [{'id': str(item.get('id') or ''), 'error': error} for item in items or []],
            'error': error,
        }
    except Exception as exc:
        rollback = True
        error = build_error_payload(
            'POP3_CONNECT_FAILED',
            sanitize_error_details(str(exc)) or 'POP3 连接失败',
            'POP3ConnectError',
            502,
            '',
        )
        return {
            'success': False,
            'success_count': 0 if rollback else success_count,
            'failed_count': len(items or []) if rollback else max(0, len(items or []) - success_count),
            'deleted_ids': [] if rollback else deleted_ids,
            'updated_ids': [],
            'errors': [{'id': str(item.get('id') or ''), 'error': error} for item in items or []],
            'error': error,
        }
    finally:
        if mail:
            close_pop3_connection(mail, rollback=rollback)


def quote_imap_id_value(value: str) -> str:
    return str(value or '').replace('\\', '\\\\').replace('"', r'\"')


def build_imap_id_payload() -> Optional[str]:
    parts = []
    for key, value in IMAP_IDENTITY_FIELDS.items():
        if not value:
            continue
        parts.append(f'"{quote_imap_id_value(key)}"')
        parts.append(f'"{quote_imap_id_value(value)}"')
    if not parts:
        return None
    return f'({" ".join(parts)})'


imap_id_commands_lock = threading.Lock()


def send_imap_id(mail, provider: str, imap_host: str) -> Dict[str, Any]:
    payload = build_imap_id_payload()
    if not payload:
        return {'attempted': False, 'reason': 'empty_payload'}
    if not hasattr(mail, 'xatom'):
        return {'attempted': False, 'reason': 'xatom_not_supported'}

    try:
        current_state = getattr(mail, 'state', '')
        with imap_id_commands_lock:
            command_states = tuple(imaplib.Commands.get('ID', ()))
            if current_state and current_state not in command_states:
                imaplib.Commands['ID'] = (*command_states, current_state)
        status, response = mail.xatom('ID', payload)
        return {
            'attempted': True,
            'status': str(status),
            'response': sanitize_error_details(str(response or ''))[:300],
            'fields': [key for key, value in IMAP_IDENTITY_FIELDS.items() if value],
            'provider': provider,
            'imap_host': imap_host,
        }
    except Exception as exc:
        return {
            'attempted': True,
            'status': type(exc).__name__,
            'response': sanitize_error_details(str(exc))[:300],
            'fields': [key for key, value in IMAP_IDENTITY_FIELDS.items() if value],
            'provider': provider,
            'imap_host': imap_host,
        }


def login_imap_with_client_identity(mail, email_addr: str, imap_password: str,
                                    provider: str = 'custom', imap_host: str = '') -> Dict[str, Any]:
    """完成密码登录后发送 IMAP ID，再由调用方选择邮箱文件夹。"""
    mail.login(email_addr, imap_password)
    return send_imap_id(mail, provider, imap_host)


def build_imap_select_variants(folder_name: str) -> List[str]:
    raw_name = str(folder_name or '').strip()
    if not raw_name:
        return []

    unquoted_name = raw_name[1:-1] if raw_name.startswith('"') and raw_name.endswith('"') and len(raw_name) >= 2 else raw_name
    variants = []
    for candidate in (raw_name, unquoted_name, f'"{unquoted_name}"'):
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


def try_select_imap_folder(mail, folder_name: str, readonly: bool = True) -> tuple[Optional[str], List[Dict[str, Any]]]:
    if not folder_name:
        return None, []

    attempts = []
    readonly_modes = [readonly]
    if readonly:
        readonly_modes.append(False)

    for use_readonly in readonly_modes:
        for candidate in build_imap_select_variants(folder_name):
            try:
                status, response = mail.select(candidate, readonly=use_readonly)
                attempts.append({
                    'folder': candidate,
                    'readonly': use_readonly,
                    'status': str(status),
                    'response': sanitize_error_details(str(response or ''))[:200],
                })
                if status == 'OK':
                    return candidate, attempts
            except imaplib.IMAP4.readonly:
                attempts.append({
                    'folder': candidate,
                    'readonly': use_readonly,
                    'status': 'READONLY',
                    'response': 'mailbox selected as read-only',
                })
                return candidate, attempts
            except Exception as exc:
                attempts.append({
                    'folder': candidate,
                    'readonly': use_readonly,
                    'status': type(exc).__name__,
                    'response': sanitize_error_details(str(exc))[:200],
                })
    return None, attempts


def extract_imap_exists_count(select_response: Any) -> int:
    if isinstance(select_response, (list, tuple)):
        for item in select_response:
            if isinstance(item, (bytes, bytearray)):
                text = item.decode('utf-8', errors='ignore').strip()
            else:
                text = str(item or '').strip()
            if text.isdigit():
                try:
                    return int(text)
                except ValueError:
                    continue
    text = str(select_response or '')
    match = re.search(r"\b(\d+)\b", text)
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return 0
    return 0


def resolve_imap_folder(mail, provider: str, folder: str, readonly: bool = True) -> tuple[Optional[str], Dict[str, Any]]:
    candidates = []
    for folder_name in get_imap_folder_candidates(provider, folder):
        if folder_name and folder_name not in candidates:
            candidates.append(folder_name)

    select_attempts = []
    for folder_name in candidates:
        selected, attempts = try_select_imap_folder(mail, folder_name, readonly=readonly)
        select_attempts.extend(attempts)
        if selected:
            diagnostics = {'tried_folders': candidates}
            if attempts and any(not item.get('readonly', True) for item in attempts):
                diagnostics['fallback_mode'] = 'select'
            if select_attempts:
                diagnostics['select_attempts'] = select_attempts[-10:]
            return selected, diagnostics

    available_folders = list_imap_mailboxes(mail)
    ranked_folders = rank_imap_listed_mailboxes(folder, candidates, available_folders)
    for folder_name in ranked_folders:
        selected, attempts = try_select_imap_folder(mail, folder_name, readonly=readonly)
        select_attempts.extend(attempts)
        if selected:
            return selected, {
                'tried_folders': candidates,
                'available_folders': available_folders[:20],
                'matched_folders': ranked_folders[:10],
                'fallback_mode': 'select' if any(not item.get('readonly', True) for item in attempts) else '',
                'select_attempts': select_attempts[-10:],
            }

    diagnostics = {'tried_folders': candidates}
    if available_folders:
        diagnostics['available_folders'] = available_folders[:20]
    if ranked_folders:
        diagnostics['matched_folders'] = ranked_folders[:10]
    if select_attempts:
        diagnostics['select_attempts'] = select_attempts[-10:]
    return None, diagnostics


def normalize_imap_auth_error(provider: str, imap_host: str, raw_message: str) -> str:
    message = sanitize_error_details(str(raw_message or '')).strip() or 'IMAP 认证失败'
    if 'unsafe login' in message.lower():
        if (provider or '').strip().lower() in {'126', '163'}:
            return '网易邮箱拦截了当前 IMAP 登录（Unsafe Login），请在网页端开启 IMAP 并使用客户端授权码；若仍失败，说明当前网络或服务器 IP 被风控'
        return '邮箱服务商拦截了当前 IMAP 登录（Unsafe Login），请检查是否已开启 IMAP 并改用授权码'
    if (provider or '').strip().lower() == 'gmail':
        return 'IMAP 认证失败，请使用 Gmail 应用专用密码并确认已开启 IMAP'
    if ((provider or '').strip().lower() == 'outlook' or (imap_host or '').strip().lower() in {IMAP_SERVER_NEW, IMAP_SERVER_OLD}) and 'basicauthblocked' in message.lower():
        return 'Outlook 已阻止 Basic Auth，请改用 Outlook OAuth 导入'
    return message


def get_imap_access_block_error(provider: str, folder: str, diagnostics: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    attempts = diagnostics.get('select_attempts') or []
    unsafe_attempts = []
    for item in attempts:
        response_text = str(item.get('response') or '')
        status_text = str(item.get('status') or '')
        if 'unsafe login' in response_text.lower() or 'unsafe login' in status_text.lower():
            unsafe_attempts.append(item)

    if not unsafe_attempts:
        return None

    provider_key = (provider or '').strip().lower()
    if provider_key in {'126', '163'}:
        message = '网易邮箱拦截了当前 IMAP 登录（Unsafe Login），请在网页端开启 IMAP 并使用客户端授权码；若仍失败，说明当前网络或服务器 IP 被网易风控'
    else:
        message = '邮箱服务商拦截了当前 IMAP 登录（Unsafe Login），请确认已开启 IMAP、使用授权码，并检查当前网络或代理是否被风控'

    return build_error_payload(
        'IMAP_UNSAFE_LOGIN_BLOCKED',
        message,
        'IMAPSecurityError',
        403,
        {
            'provider': provider,
            'folder': folder,
            **diagnostics,
        }
    )


def search_imap_message_ids(mail) -> tuple[Optional[List[bytes]], str, List[Dict[str, Any]]]:
    attempts: List[Dict[str, Any]] = []

    try:
        status, data = mail.uid('SEARCH', None, 'ALL')
        attempts.append({
            'mode': 'uid',
            'status': str(status),
            'response': sanitize_error_details(str(data or ''))[:200],
        })
        if status == 'OK':
            payload = data[0] if data else b''
            return payload.split() if payload else [], 'uid', attempts
    except Exception as exc:
        attempts.append({
            'mode': 'uid',
            'status': type(exc).__name__,
            'response': sanitize_error_details(str(exc))[:200],
        })

    try:
        status, data = mail.search(None, 'ALL')
        attempts.append({
            'mode': 'sequence',
            'status': str(status),
            'response': sanitize_error_details(str(data or ''))[:200],
        })
        if status == 'OK':
            payload = data[0] if data else b''
            return payload.split() if payload else [], 'sequence', attempts
    except Exception as exc:
        attempts.append({
            'mode': 'sequence',
            'status': type(exc).__name__,
            'response': sanitize_error_details(str(exc))[:200],
        })

    return None, '', attempts


def build_sequence_message_ids(total_messages: int) -> List[bytes]:
    if total_messages <= 0:
        return []
    return [str(index).encode('utf-8') for index in range(1, total_messages + 1)]


def has_imap_fetch_payload(data: Any) -> bool:
    if not data:
        return False

    items = data if isinstance(data, (list, tuple)) else [data]
    for item in items:
        if not isinstance(item, tuple) or len(item) < 2:
            continue
        payload = item[1]
        if payload is None:
            continue
        if isinstance(payload, memoryview):
            payload = payload.tobytes()
        if isinstance(payload, (bytes, bytearray)):
            if payload:
                return True
            continue
        if str(payload):
            return True
    return False


def parse_imap_fetch_response(data: Any) -> tuple[bytes | None, str]:
    raw_email = None
    response_fragments: List[str] = []
    items = data if isinstance(data, (list, tuple)) else [data]

    for item in items:
        if item is None:
            continue

        if isinstance(item, tuple):
            tuple_items = list(item)
            if tuple_items:
                head = tuple_items[0]
                if isinstance(head, memoryview):
                    head = head.tobytes()
                if isinstance(head, (bytes, bytearray)):
                    response_fragments.append(head.decode('utf-8', errors='ignore'))
                elif head is not None:
                    response_fragments.append(str(head))

            for payload in tuple_items[1:]:
                if isinstance(payload, memoryview):
                    payload = payload.tobytes()
                if raw_email is None and isinstance(payload, (bytes, bytearray)) and payload:
                    raw_email = bytes(payload)
                    continue
                if isinstance(payload, (bytes, bytearray)):
                    response_fragments.append(payload.decode('utf-8', errors='ignore'))
                elif payload is not None:
                    response_fragments.append(str(payload))
            continue

        if isinstance(item, memoryview):
            item = item.tobytes()
        if isinstance(item, (bytes, bytearray)):
            response_fragments.append(item.decode('utf-8', errors='ignore'))
        else:
            response_fragments.append(str(item))

    return raw_email, ' '.join(fragment for fragment in response_fragments if fragment).strip()


_IMAP_NUMERIC_ID_RE = re.compile(r'^[1-9]\d{0,15}$')


def validate_imap_message_id(message_id: Any) -> str:
    """严格校验 IMAP UID / Sequence Number，阻断协议命令注入与范围通配放大。"""
    message_text = (
        message_id.decode('utf-8', errors='ignore')
        if isinstance(message_id, (bytes, bytearray))
        else str(message_id or '')
    ).strip()
    if not _IMAP_NUMERIC_ID_RE.fullmatch(message_text):
        raise ValueError('无效的 IMAP 邮件 ID')
    return message_text


def fetch_imap_message(mail, message_id: Any, query: str, preferred_mode: str = 'uid') -> tuple[str, Any, str, List[Dict[str, Any]]]:
    try:
        message_text = validate_imap_message_id(message_id)
    except ValueError as exc:
        return 'NO', None, '', [{'mode': preferred_mode, 'status': 'ValueError', 'response': str(exc), 'payload_present': False}]
    modes = [preferred_mode]
    if preferred_mode != 'uid':
        modes.append('uid')
    if preferred_mode != 'sequence':
        modes.append('sequence')

    attempts: List[Dict[str, Any]] = []
    for mode in modes:
        try:
            if mode == 'uid':
                status, data = mail.uid('FETCH', message_text, query)
            else:
                status, data = mail.fetch(message_text, query)
            payload_present = has_imap_fetch_payload(data)
            attempts.append({
                'mode': mode,
                'status': str(status),
                'response': sanitize_error_details(str(data or ''))[:200],
                'payload_present': payload_present,
            })
            if status == 'OK' and payload_present:
                return status, data, mode, attempts
        except Exception as exc:
            attempts.append({
                'mode': mode,
                'status': type(exc).__name__,
                'response': sanitize_error_details(str(exc))[:200],
            })
    return 'NO', None, '', attempts


def store_imap_message_flags(mail, message_id: Any, action: str = '+FLAGS.SILENT',
                             flags: str = r'(\Seen)',
                             preferred_mode: str = 'uid') -> tuple[bool, str, List[Dict[str, Any]]]:
    try:
        message_text = validate_imap_message_id(message_id)
    except ValueError as exc:
        return False, '', [{'mode': preferred_mode, 'status': 'ValueError', 'response': str(exc)}]
    modes = [preferred_mode]
    if preferred_mode != 'uid':
        modes.append('uid')
    if preferred_mode != 'sequence':
        modes.append('sequence')

    attempts: List[Dict[str, Any]] = []
    for mode in modes:
        try:
            if mode == 'uid':
                status, data = mail.uid('STORE', message_text, action, flags)
            else:
                status, data = mail.store(message_text, action, flags)
            attempts.append({
                'mode': mode,
                'status': str(status),
                'response': sanitize_error_details(str(data or ''))[:200],
            })
            if status == 'OK':
                return True, mode, attempts
        except Exception as exc:
            attempts.append({
                'mode': mode,
                'status': type(exc).__name__,
                'response': sanitize_error_details(str(exc))[:200],
            })
    return False, '', attempts


def mark_email_items_seen_imap(mail, items: List[Dict[str, Any]], provider: str,
                               default_mode: str = 'uid') -> Dict[str, Any]:
    success_count = 0
    updated_ids: List[str] = []
    errors: List[Any] = []
    grouped_items: Dict[str, List[Dict[str, Any]]] = {}

    for item in items or []:
        message_id = str(item.get('id', '') or '').strip()
        folder = str(item.get('folder', 'inbox') or 'inbox').strip().lower()
        if not message_id:
            errors.append({
                'id': '',
                'error': build_error_payload(
                    'EMAIL_MARK_READ_INVALID',
                    'message_id 不能为空',
                    'ValidationError',
                    400,
                    item
                )
            })
            continue
        grouped_items.setdefault(folder, []).append({
            'id': message_id,
            'folder': folder,
            'id_mode': str(item.get('id_mode', '') or '').strip().lower(),
        })

    for folder, folder_items in grouped_items.items():
        selected_folder, folder_diagnostics = resolve_imap_folder(mail, provider, folder, readonly=False)
        if not selected_folder:
            folder_error = build_error_payload(
                'IMAP_FOLDER_NOT_FOUND',
                'IMAP 文件夹不存在或无权访问',
                'IMAPFolderError',
                400,
                {
                    'provider': provider,
                    'folder': folder,
                    **folder_diagnostics,
                }
            )
            errors.extend({'id': item['id'], 'error': folder_error} for item in folder_items)
            continue

        for item in folder_items:
            preferred_mode = item.get('id_mode') or default_mode
            success, used_mode, attempts = store_imap_message_flags(
                mail,
                item['id'],
                preferred_mode=preferred_mode
            )
            if success:
                success_count += 1
                updated_ids.append(item['id'])
                item['id_mode'] = used_mode
                continue

            errors.append({
                'id': item['id'],
                'error': build_error_payload(
                    'EMAIL_MARK_READ_FAILED',
                    '标记邮件已读失败',
                    'IMAPStoreError',
                    502,
                    {
                        'provider': provider,
                        'folder': selected_folder,
                        'message_id': item['id'],
                        'store_attempts': attempts[:10],
                    }
                )
            })

    total_count = sum(len(group) for group in grouped_items.values())
    failed_count = total_count - success_count + sum(1 for item in errors if not item.get('id'))
    return {
        'success': failed_count == 0,
        'success_count': success_count,
        'failed_count': failed_count,
        'updated_ids': updated_ids,
        'errors': errors,
    }


def mark_emails_read_imap_batch(email_addr: str, client_id: str, refresh_token: str,
                                items: List[Dict[str, Any]], server: str = IMAP_SERVER_NEW,
                                proxy_url: str = None,
                                fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    access_token = get_access_token_imap(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not access_token:
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'updated_ids': [],
            'errors': [build_error_payload('IMAP_TOKEN_FAILED', '获取访问令牌失败', 'IMAPError', 401, '')],
        }

    connection = None
    had_error = False
    try:
        connection = create_imap_connection(server, IMAP_PORT, proxy_url)
        auth_string = f"user={email_addr}\1auth=Bearer {access_token}\1\1".encode('utf-8')
        connection.authenticate('XOAUTH2', lambda x: auth_string)
        return mark_email_items_seen_imap(connection, items, 'outlook', default_mode='sequence')
    except Exception as exc:
        had_error = True
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'updated_ids': [],
            'errors': [build_error_payload('IMAP_CONNECT_FAILED', 'IMAP 连接失败', type(exc).__name__, 502, str(exc))],
        }
    finally:
        close_imap_connection(connection, had_error=had_error)


def mark_emails_read_imap_generic_result(email_addr: str, imap_password: str, imap_host: str,
                                         items: List[Dict[str, Any]], imap_port: int = 993,
                                         provider: str = 'custom', proxy_url: str = '') -> Dict[str, Any]:
    mail = None
    try:
        mail = create_imap_connection(imap_host, imap_port, proxy_url)
        try:
            login_imap_with_client_identity(
                mail, email_addr, imap_password, provider, imap_host
            )
        except imaplib.IMAP4.error as exc:
            return {
                'success': False,
                'success_count': 0,
                'failed_count': len(items or []),
                'updated_ids': [],
                'errors': [build_error_payload(
                    'IMAP_AUTH_FAILED',
                    normalize_imap_auth_error(provider, imap_host, str(exc)),
                    'IMAPAuthError',
                    401,
                    ''
                )],
            }
        return mark_email_items_seen_imap(mail, items, provider, default_mode='uid')
    except Exception as exc:
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'updated_ids': [],
            'errors': [build_error_payload('IMAP_CONNECT_FAILED', sanitize_error_details(str(exc)) or 'IMAP 连接失败', 'IMAPConnectError', 502, '')],
        }
    finally:
        if mail:
            try:
                mail.logout()
            except Exception:
                pass


def delete_email_items_imap(mail, items: List[Dict[str, Any]], provider: str,
                            default_mode: str = 'uid') -> Dict[str, Any]:
    """通过 IMAP 永久删除邮件：标记 \\Deleted 后 EXPUNGE。"""
    success_count = 0
    deleted_ids: List[str] = []
    errors: List[Any] = []
    grouped_items: Dict[str, List[Dict[str, Any]]] = {}

    for item in items or []:
        message_id = str(item.get('id', '') or '').strip()
        folder = str(item.get('folder', 'inbox') or 'inbox').strip().lower()
        if not message_id:
            errors.append({
                'id': '',
                'error': build_error_payload(
                    'EMAIL_DELETE_INVALID',
                    'message_id 不能为空',
                    'ValidationError',
                    400,
                    item
                )
            })
            continue
        grouped_items.setdefault(folder, []).append({
            'id': message_id,
            'folder': folder,
            'id_mode': str(item.get('id_mode', '') or '').strip().lower(),
        })

    for folder, folder_items in grouped_items.items():
        selected_folder, folder_diagnostics = resolve_imap_folder(mail, provider, folder, readonly=False)
        if not selected_folder:
            folder_error = build_error_payload(
                'IMAP_FOLDER_NOT_FOUND',
                'IMAP 文件夹不存在或无权访问',
                'IMAPFolderError',
                400,
                {
                    'provider': provider,
                    'folder': folder,
                    **folder_diagnostics,
                }
            )
            errors.extend({'id': item['id'], 'error': folder_error} for item in folder_items)
            continue

        folder_deleted_ids: List[str] = []
        for item in folder_items:
            preferred_mode = item.get('id_mode') or default_mode
            success, used_mode, attempts = store_imap_message_flags(
                mail,
                item['id'],
                action='+FLAGS.SILENT',
                flags=r'(\Deleted)',
                preferred_mode=preferred_mode,
            )
            if success:
                folder_deleted_ids.append(item['id'])
                item['id_mode'] = used_mode
                continue

            errors.append({
                'id': item['id'],
                'error': build_error_payload(
                    'EMAIL_DELETE_FAILED',
                    '删除邮件失败',
                    'IMAPStoreError',
                    502,
                    {
                        'provider': provider,
                        'folder': selected_folder,
                        'message_id': item['id'],
                        'store_attempts': attempts[:10],
                    }
                )
            })

        if not folder_deleted_ids:
            continue

        try:
            expunge_status, expunge_data = mail.expunge()
            if expunge_status != 'OK':
                raise imaplib.IMAP4.error(str(expunge_data or expunge_status))
            success_count += len(folder_deleted_ids)
            deleted_ids.extend(folder_deleted_ids)
        except Exception as exc:
            expunge_error = build_error_payload(
                'EMAIL_DELETE_EXPUNGE_FAILED',
                '邮件已标记删除，但永久清除失败',
                type(exc).__name__,
                502,
                {
                    'provider': provider,
                    'folder': selected_folder,
                    'message_ids': folder_deleted_ids[:20],
                    'details': sanitize_error_details(str(exc))[:200],
                }
            )
            errors.extend({'id': message_id, 'error': expunge_error} for message_id in folder_deleted_ids)

    total_count = sum(len(group) for group in grouped_items.values())
    failed_count = total_count - success_count + sum(1 for item in errors if not item.get('id'))
    return {
        'success': failed_count == 0,
        'success_count': success_count,
        'failed_count': failed_count,
        'deleted_ids': deleted_ids,
        'updated_ids': deleted_ids,
        'errors': errors,
    }


def delete_emails_imap_batch(email_addr: str, client_id: str, refresh_token: str,
                             items: List[Dict[str, Any]], server: str = IMAP_SERVER_NEW,
                             proxy_url: str = None,
                             fallback_proxy_urls: Optional[List[str]] = None) -> Dict[str, Any]:
    access_token = get_access_token_imap(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not access_token:
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'deleted_ids': [],
            'updated_ids': [],
            'errors': [build_error_payload('IMAP_TOKEN_FAILED', '获取访问令牌失败', 'IMAPError', 401, '')],
        }

    connection = None
    had_error = False
    try:
        connection = create_imap_connection(server, IMAP_PORT, proxy_url)
        auth_string = f"user={email_addr}\1auth=Bearer {access_token}\1\1".encode('utf-8')
        connection.authenticate('XOAUTH2', lambda x: auth_string)
        return delete_email_items_imap(connection, items, 'outlook', default_mode='sequence')
    except Exception as exc:
        had_error = True
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'deleted_ids': [],
            'updated_ids': [],
            'errors': [build_error_payload('IMAP_CONNECT_FAILED', 'IMAP 连接失败', type(exc).__name__, 502, str(exc))],
        }
    finally:
        close_imap_connection(connection, had_error=had_error)


def delete_emails_imap_generic_result(email_addr: str, imap_password: str, imap_host: str,
                                      items: List[Dict[str, Any]], imap_port: int = 993,
                                      provider: str = 'custom', proxy_url: str = '') -> Dict[str, Any]:
    mail = None
    try:
        mail = create_imap_connection(imap_host, imap_port, proxy_url)
        try:
            login_imap_with_client_identity(
                mail, email_addr, imap_password, provider, imap_host
            )
        except imaplib.IMAP4.error as exc:
            return {
                'success': False,
                'success_count': 0,
                'failed_count': len(items or []),
                'deleted_ids': [],
                'updated_ids': [],
                'errors': [build_error_payload(
                    'IMAP_AUTH_FAILED',
                    normalize_imap_auth_error(provider, imap_host, str(exc)),
                    'IMAPAuthError',
                    401,
                    ''
                )],
            }
        return delete_email_items_imap(mail, items, provider, default_mode='uid')
    except Exception as exc:
        return {
            'success': False,
            'success_count': 0,
            'failed_count': len(items or []),
            'deleted_ids': [],
            'updated_ids': [],
            'errors': [build_error_payload('IMAP_CONNECT_FAILED', sanitize_error_details(str(exc)) or 'IMAP 连接失败', 'IMAPConnectError', 502, '')],
        }
    finally:
        if mail:
            try:
                mail.logout()
            except Exception:
                pass


def get_emails_imap_generic(email_addr: str, imap_password: str, imap_host: str,
                            imap_port: int = 993, folder: str = 'inbox',
                            provider: str = 'custom', skip: int = 0, top: int = 20,
                            proxy_url: str = '') -> Dict[str, Any]:
    mail = None
    imap_id_info = {}
    try:
        skip = max(0, int(skip or 0))
        top = max(1, int(top or 20))
        mail = create_imap_connection(imap_host, imap_port, proxy_url)
        try:
            imap_id_info = login_imap_with_client_identity(
                mail, email_addr, imap_password, provider, imap_host
            )
        except imaplib.IMAP4.error as exc:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_AUTH_FAILED',
                    normalize_imap_auth_error(provider, imap_host, str(exc)),
                    'IMAPAuthError',
                    401,
                    ''
                ),
                'error_code': 'IMAP_AUTH_FAILED'
            }
        selected, folder_diagnostics = resolve_imap_folder(mail, provider, folder, readonly=True)
        if not selected:
            if imap_id_info:
                folder_diagnostics = {**folder_diagnostics, 'imap_id': imap_id_info}
            blocked_error = get_imap_access_block_error(provider, folder, folder_diagnostics)
            if blocked_error:
                return {
                    'success': False,
                    'error': blocked_error,
                    'error_code': 'IMAP_UNSAFE_LOGIN_BLOCKED'
                }
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_FOLDER_NOT_FOUND',
                    'IMAP 文件夹不存在或无权访问',
                    'IMAPFolderError',
                    400,
                    {
                        'provider': provider,
                        'folder': folder,
                        **folder_diagnostics,
                    }
                ),
                'error_code': 'IMAP_FOLDER_NOT_FOUND'
            }

        selected_exists = 0
        for attempt in reversed(folder_diagnostics.get('select_attempts') or []):
            if str(attempt.get('status') or '') == 'OK':
                selected_exists = extract_imap_exists_count(attempt.get('response'))
                if selected_exists > 0:
                    break

        message_ids, search_mode, search_attempts = search_imap_message_ids(mail)
        if message_ids is None:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_SEARCH_FAILED',
                    'IMAP 搜索邮件失败',
                    'IMAPSearchError',
                    502,
                    {'attempts': search_attempts[:10]}
                ),
                'error_code': 'IMAP_SEARCH_FAILED'
            }

        if not message_ids and selected_exists > 0:
            message_ids = build_sequence_message_ids(selected_exists)
            search_mode = 'sequence'

        if not message_ids:
            return {'success': True, 'emails': [], 'method': 'IMAP (Generic)', 'has_more': False}

        total = len(message_ids)
        start_idx = max(0, total - skip - top)
        end_idx = total - skip
        if start_idx >= end_idx:
            return {'success': True, 'emails': [], 'method': 'IMAP (Generic)', 'has_more': False}

        paged_uids = message_ids[start_idx:end_idx][::-1]
        emails_data = []
        for uid in paged_uids:
            try:
                f_status, f_data, fetch_mode, _fetch_attempts = fetch_imap_message(
                    mail, uid, '(FLAGS INTERNALDATE RFC822)', preferred_mode=search_mode or 'uid'
                )
                if f_status != 'OK' or not f_data:
                    continue
                raw_email, fetch_response_text = parse_imap_fetch_response(f_data)
                if not raw_email:
                    continue
                internal_date = extract_imap_internaldate(fetch_response_text)

                msg = email.message_from_bytes(raw_email)
                preview = build_email_body_preview(msg)
                emails_data.append({
                    'id': uid.decode('utf-8', errors='ignore') if isinstance(uid, (bytes, bytearray)) else str(uid),
                    'subject': decode_header_value(msg.get('Subject', '无主题')),
                    'from': decode_header_value(msg.get('From', '未知')),
                    'to': decode_header_value(msg.get('To', '')),
                    'date': internal_date or msg.get('Date', ''),
                    'id_mode': search_mode or 'uid',
                    'is_read': bool(re.search(r'\\Seen\b', fetch_response_text, flags=re.IGNORECASE)),
                    'has_attachments': has_message_attachments(msg),
                    'body_preview': preview,
                })
            except Exception:
                continue

        emails_data.sort(key=lambda item: parse_email_datetime(item.get('date')) or datetime.min, reverse=True)
        return {
            'success': True,
            'emails': emails_data,
            'method': 'IMAP (Generic)',
            'has_more': start_idx > 0
        }
    except Exception as exc:
        return {
            'success': False,
            'error': build_mail_fetch_error(
                exc,
                proxy_url,
                '获取邮件',
                legacy_code='IMAP_CONNECT_FAILED',
                legacy_message=sanitize_error_details(str(exc)) or 'IMAP 连接失败',
                legacy_type='IMAPConnectError',
                legacy_status=502,
            ),
            'error_code': 'IMAP_CONNECT_FAILED'
        }
    finally:
        if mail:
            try:
                mail.logout()
            except Exception:
                pass


def get_email_detail_imap_generic_result(email_addr: str, imap_password: str, imap_host: str,
                                         imap_port: int = 993, message_id: str = '',
                                         folder: str = 'inbox', provider: str = 'custom',
                                         proxy_url: str = '') -> Dict[str, Any]:
    if not message_id:
        return {'success': False, 'error': build_error_payload('EMAIL_DETAIL_INVALID', 'message_id 不能为空', 'ValidationError', 400, '')}

    mail = None
    imap_id_info = {}
    try:
        mail = create_imap_connection(imap_host, imap_port, proxy_url)
        try:
            imap_id_info = login_imap_with_client_identity(
                mail, email_addr, imap_password, provider, imap_host
            )
        except imaplib.IMAP4.error as exc:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_AUTH_FAILED',
                    normalize_imap_auth_error(provider, imap_host, str(exc)),
                    'IMAPAuthError',
                    401,
                    ''
                )
            }
        selected, folder_diagnostics = resolve_imap_folder(mail, provider, folder, readonly=True)
        if not selected:
            if imap_id_info:
                folder_diagnostics = {**folder_diagnostics, 'imap_id': imap_id_info}
            blocked_error = get_imap_access_block_error(provider, folder, folder_diagnostics)
            if blocked_error:
                return {
                    'success': False,
                    'error': blocked_error
                }
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_FOLDER_NOT_FOUND',
                    'IMAP 文件夹不存在或无权访问',
                    'IMAPFolderError',
                    400,
                    {
                        'provider': provider,
                        'folder': folder,
                        **folder_diagnostics,
                    }
                )
            }

        status, msg_data, _fetch_mode, _fetch_attempts = fetch_imap_message(
            mail, str(message_id), '(RFC822)', preferred_mode='uid'
        )
        if status != 'OK' or not msg_data:
            return {
                'success': False,
                'error': build_error_payload(
                    'EMAIL_DETAIL_FETCH_FAILED',
                    '获取邮件详情失败',
                    'IMAPFetchError',
                    502,
                    {
                        'status': status,
                        'provider': provider,
                        'folder': selected,
                        'message_id': str(message_id),
                        'fetch_attempts': _fetch_attempts[:10],
                    }
                )
            }

        raw_email = None
        for item in msg_data:
            if isinstance(item, tuple) and len(item) >= 2:
                raw_email = item[1]
                break
        if not raw_email:
            return {
                'success': False,
                'error': build_error_payload(
                    'EMAIL_DETAIL_FETCH_FAILED',
                    '获取邮件详情失败',
                    'IMAPFetchError',
                    502,
                    {
                        'provider': provider,
                        'folder': selected,
                        'message_id': str(message_id),
                        'fetch_attempts': _fetch_attempts[:10],
                    }
                )
            }

        msg = email.message_from_bytes(raw_email)
        return {
            'success': True,
            'email': build_email_detail_from_message(msg, str(message_id))
        }
    except Exception as exc:
        return {'success': False, 'error': build_error_payload('IMAP_CONNECT_FAILED', sanitize_error_details(str(exc)) or 'IMAP 连接失败', 'IMAPConnectError', 502, '')}
    finally:
        if mail:
            try:
                mail.logout()
            except Exception:
                pass


def download_email_attachment_imap_result(account: str, client_id: str, refresh_token: str, message_id: str,
                                          attachment_id: str, folder: str = 'inbox', proxy_url: str = None,
                                          fallback_proxy_urls: Optional[List[str]] = None,
                                          preferred_id_mode: str = 'uid') -> Dict[str, Any]:
    """使用 Outlook IMAP 下载邮件附件"""
    access_token = get_access_token_imap(client_id, refresh_token, proxy_url, fallback_proxy_urls)
    if not access_token:
        return {
            'success': False,
            'error': build_error_payload(
                'IMAP_TOKEN_FAILED',
                '获取访问令牌失败',
                'IMAPError',
                401,
                ''
            )
        }

    connection = None
    try:
        connection = create_imap_connection(IMAP_SERVER_NEW, IMAP_PORT, proxy_url)
        auth_string = f"user={account}\1auth=Bearer {access_token}\1\1".encode('utf-8')
        connection.authenticate('XOAUTH2', lambda x: auth_string)

        selected_folder, _ = resolve_imap_folder(connection, 'outlook', folder, readonly=True)
        if not selected_folder:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_FOLDER_NOT_FOUND',
                    'IMAP 文件夹不存在或无权访问',
                    'IMAPFolderError',
                    400,
                    {'folder': folder}
                )
            }

        preferred_mode = str(preferred_id_mode or 'uid').strip().lower()
        if preferred_mode not in {'uid', 'sequence'}:
            preferred_mode = 'uid'
        status, msg_data, _fetch_mode, fetch_attempts = fetch_imap_message(
            connection,
            message_id,
            '(RFC822)',
            preferred_mode=preferred_mode,
        )
        if status != 'OK' or not msg_data:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_FETCH_FAILED',
                    '获取附件失败',
                    'IMAPFetchError',
                    502,
                    {'message_id': str(message_id), 'fetch_attempts': fetch_attempts[:10]}
                )
            }

        raw_email, _fetch_response_text = parse_imap_fetch_response(msg_data)
        if not raw_email:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_FETCH_FAILED',
                    '获取附件失败',
                    'IMAPFetchError',
                    502,
                    {'message_id': str(message_id), 'fetch_attempts': fetch_attempts[:10]}
                )
            }
        msg = email.message_from_bytes(raw_email)
        attachment = get_message_attachment_by_id(msg, attachment_id)
        if not attachment:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_NOT_FOUND',
                    '附件不存在',
                    'NotFoundError',
                    404,
                    {'attachment_id': attachment_id}
                )
            }

        return {
            'success': True,
            'filename': attachment.get('name', 'attachment'),
            'content_type': attachment.get('content_type', 'application/octet-stream'),
            'content': attachment.get('content', b''),
        }
    except Exception as exc:
        return {
            'success': False,
            'error': build_error_payload(
                'ATTACHMENT_FETCH_FAILED',
                '获取附件失败',
                type(exc).__name__,
                500,
                str(exc)
            )
        }
    finally:
        if connection:
            try:
                connection.logout()
            except Exception:
                pass


def download_email_attachment_imap_generic_result(email_addr: str, imap_password: str, imap_host: str,
                                                  imap_port: int = 993, message_id: str = '',
                                                  attachment_id: str = '', folder: str = 'inbox',
                                                  provider: str = 'custom', proxy_url: str = '') -> Dict[str, Any]:
    """使用通用 IMAP 下载邮件附件"""
    if not message_id or not attachment_id:
        return {'success': False, 'error': build_error_payload('ATTACHMENT_INVALID', '附件参数不完整', 'ValidationError', 400, '')}

    mail = None
    try:
        mail = create_imap_connection(imap_host, imap_port, proxy_url)
        try:
            login_imap_with_client_identity(
                mail, email_addr, imap_password, provider, imap_host
            )
        except imaplib.IMAP4.error as exc:
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_AUTH_FAILED',
                    normalize_imap_auth_error(provider, imap_host, str(exc)),
                    'IMAPAuthError',
                    401,
                    ''
                )
            }
        selected, folder_diagnostics = resolve_imap_folder(mail, provider, folder, readonly=True)
        if not selected:
            blocked_error = get_imap_access_block_error(provider, folder, folder_diagnostics)
            if blocked_error:
                return {
                    'success': False,
                    'error': blocked_error
                }
            return {
                'success': False,
                'error': build_error_payload(
                    'IMAP_FOLDER_NOT_FOUND',
                    'IMAP 文件夹不存在或无权访问',
                    'IMAPFolderError',
                    400,
                    {
                        'provider': provider,
                        'folder': folder,
                        **folder_diagnostics,
                    }
                )
            }

        status, msg_data, _fetch_mode, fetch_attempts = fetch_imap_message(
            mail, str(message_id), '(RFC822)', preferred_mode='uid'
        )
        if status != 'OK' or not msg_data:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_FETCH_FAILED',
                    '获取附件失败',
                    'IMAPFetchError',
                    502,
                    {
                        'provider': provider,
                        'folder': selected,
                        'message_id': str(message_id),
                        'fetch_attempts': fetch_attempts[:10],
                    }
                )
            }

        raw_email = None
        for item in msg_data:
            if isinstance(item, tuple) and len(item) >= 2:
                raw_email = item[1]
                break
        if not raw_email:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_FETCH_FAILED',
                    '获取附件失败',
                    'IMAPFetchError',
                    502,
                    {
                        'provider': provider,
                        'folder': selected,
                        'message_id': str(message_id),
                    }
                )
            }

        msg = email.message_from_bytes(raw_email)
        attachment = get_message_attachment_by_id(msg, attachment_id)
        if not attachment:
            return {
                'success': False,
                'error': build_error_payload(
                    'ATTACHMENT_NOT_FOUND',
                    '附件不存在',
                    'NotFoundError',
                    404,
                    {'attachment_id': attachment_id}
                )
            }

        return {
            'success': True,
            'filename': attachment.get('name', 'attachment'),
            'content_type': attachment.get('content_type', 'application/octet-stream'),
            'content': attachment.get('content', b''),
        }
    except Exception as exc:
        return {
            'success': False,
            'error': build_error_payload(
                'IMAP_CONNECT_FAILED',
                sanitize_error_details(str(exc)) or 'IMAP 连接失败',
                'IMAPConnectError',
                502,
                ''
            )
        }
    finally:
        if mail:
            try:
                mail.logout()
            except Exception:
                pass


def parse_email_datetime(value: str) -> Optional[datetime]:
    """兼容旧共享全局名，实际实现位于 email_management_web.mail_datetime。"""
    return parse_mail_datetime(value)


def login_required(f):
    """登录验证装饰器"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not is_web_login_session_valid():
            if session.get('logged_in'):
                clear_web_login_session()
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'success': False, 'error': '请先登录', 'need_login': True}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    decorated_function._requires_login = True
    return decorated_function


def normalize_api_key(value: Any) -> str:
    """规范化 API Key，确保比较输入为稳定字符串。"""
    return str(value or '').strip()


def api_key_required(f):
    """API Key 验证装饰器（用于对外 API，含频率限制与防暴力枚举）"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        client_ip = request.remote_addr or 'unknown'
        rate_ok, retry_after = check_sliding_window_rate_limit(
            'external_api_req', client_ip, limit=120, window_seconds=60
        )
        if not rate_ok:
            return jsonify({'success': False, 'error': f'请求过于频繁，请在 {retry_after} 秒后重试'}), 429

        # 从 Header（推荐）或兼容查询参数获取 API Key
        api_key = normalize_api_key(
            request.headers.get('X-API-Key')
            or request.args.get('api_key')
            or request.args.get('apikey')
        )
        if not api_key:
            return jsonify({'success': False, 'error': '缺少 API Key，请通过请求头 X-API-Key 提供'}), 401

        # 验证 API Key
        stored_key = normalize_api_key(get_external_api_key())
        if not stored_key:
            return jsonify({'success': False, 'error': '未配置对外 API Key，请在系统设置中配置'}), 403

        if not secrets.compare_digest(api_key, stored_key):
            fail_ok, fail_wait = check_sliding_window_rate_limit(
                'external_api_fail', client_ip, limit=10, window_seconds=600
            )
            if not fail_ok:
                return jsonify({'success': False, 'error': f'无效 API Key 尝试过多，请在 {fail_wait} 秒后重试'}), 429
            return jsonify({'success': False, 'error': 'API Key 无效'}), 401

        return f(*args, **kwargs)
    decorated_function._requires_api_key = True
    return decorated_function


def assert_endpoint_protection(endpoint: str, protection_attr: str, protection_name: str):
    """确保动态替换后的 endpoint 仍然保留必须的鉴权保护。"""
    view_func = app.view_functions.get(endpoint)
    if view_func is None:
        raise RuntimeError(f'Endpoint 未注册: {endpoint}')
    if not getattr(view_func, protection_attr, False):
        raise RuntimeError(f'Endpoint {endpoint} 缺少 {protection_name} 保护')


# ==================== Flask 路由 ====================
