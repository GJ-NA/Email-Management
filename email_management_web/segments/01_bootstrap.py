#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Email Management Web 应用
基于 Flask 的 Web 界面，支持多邮箱管理和邮件查看
使用 SQLite 数据库存储邮箱信息，支持分组管理
支持 Cloudflare 临时邮箱服务
"""

import email
import imaplib
import poplib
import logging
import sqlite3
import os
import hashlib
import secrets
import time
import json
import re
import uuid
import threading
import smtplib
import bcrypt
import base64
import html
import socket
import ipaddress
import shutil
import subprocess
import tempfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.header import decode_header
from pathlib import Path, PurePosixPath
from typing import Optional, List, Dict, Any, Union
from urllib.parse import quote, urlparse, unquote
from zoneinfo import ZoneInfo
from flask import Flask, render_template, request, jsonify, g, session, redirect, url_for, Response, make_response
from flask.sessions import SecureCookieSessionInterface
from functools import wraps
import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from email_management_web.runtime import default_database_path, resource_path, resolve_secret_key, runtime_root
from email_management_web.mail_datetime import parse_mail_datetime

# 尝试导入 Flask-WTF CSRF 保护
try:
    from flask_wtf.csrf import CSRFProtect, generate_csrf
    CSRF_AVAILABLE = True
except ImportError:
    CSRF_AVAILABLE = False
    print("Warning: flask-wtf not installed. CSRF protection is disabled. Install with: pip install flask-wtf")

try:
    import socks
except ImportError:
    socks = None

app = Flask(
    __name__,
    template_folder=str(resource_path("templates")),
    static_folder=str(resource_path("static")),
)
# 优先使用环境变量；打包后的桌面版会在首次启动时生成并持久化 secret_key
def _is_test_runtime() -> bool:
    import sys as _sys
    return bool(
        os.getenv('PYTEST_CURRENT_TEST')
        or 'pytest' in _sys.modules
        or 'unittest' in _sys.modules
    )


def _is_placeholder_secret(value: str) -> bool:
    normalized = str(value or '').strip().lower()
    if not normalized:
        return True
    if normalized in {'admin123', 'changeme', 'change-me', 'secret', 'password', 'your-secret-key-here'}:
        return True
    return normalized.startswith('replace-with-')


def _enforce_server_secret_policy() -> bool:
    return (
        not getattr(__import__('sys'), 'frozen', False)
        and not _is_test_runtime()
        and (os.getenv('FLASK_ENV', 'production') or 'production').strip().lower() == 'production'
        and (os.getenv('ALLOW_INSECURE_DEFAULTS') or '').strip().lower() not in {'1', 'true', 'yes'}
    )


secret_key = resolve_secret_key()
if not secret_key:
    raise RuntimeError(
        "SECRET_KEY environment variable is required for server deployments. "
        "Generate one with: python -c 'import secrets; print(secrets.token_hex(32))'"
    )
if _enforce_server_secret_policy() and (_is_placeholder_secret(secret_key) or len(secret_key) < 16):
    raise RuntimeError(
        "Refusing to start in production with a placeholder or weak SECRET_KEY. "
        "Generate a strong key with: python -c 'import secrets; print(secrets.token_hex(32))'"
    )
app.secret_key = secret_key
# 限制单次 HTTP 请求体最大体积（默认 16MB），防止未认证超大报文内存耗尽 DoS
app.config['MAX_CONTENT_LENGTH'] = max(1, int(os.getenv('MAX_CONTENT_LENGTH_MB', '16') or '16')) * 1024 * 1024
# 设置有限期限 Session Cookie 的传输层上限；实际登录有效期由每个 Session 控制，永久会话使用独立的最长 Cookie 期限。
app.config['PERMANENT_SESSION_LIFETIME'] = 60 * 60 * 24 * 180  # 180 天

# Session Cookie 配置（适用于 HTTPS 代理环境）
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = (
    (os.getenv('SESSION_COOKIE_SECURE') or '').strip().lower() in {'1', 'true', 'yes', 'on'}
)


def is_private_outbound_hosts_blocked() -> bool:
    return (os.getenv('BLOCK_PRIVATE_OUTBOUND_HOSTS') or '').strip().lower() in {'1', 'true', 'yes', 'on'}


_DISALLOWED_EXTRA_NETWORKS = (
    ipaddress.ip_network('100.64.0.0/10'),   # RFC 6598 CGNAT / 阿里云 ECS 元数据 100.100.100.200
    ipaddress.ip_network('64:ff9b::/96'),    # NAT64 well-known prefix
    ipaddress.ip_network('64:ff9b:1::/48'),  # NAT64 local-use prefix
)


def _is_disallowed_outbound_ip(ip_obj) -> bool:
    mapped = getattr(ip_obj, 'ipv4_mapped', None)
    if mapped is not None:
        ip_obj = mapped
    if not ip_obj.is_global:
        return True
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    return any(ip_obj.version == net.version and ip_obj in net for net in _DISALLOWED_EXTRA_NETWORKS)


def validate_outbound_host(host: str, field_name: str = '主机地址') -> str:
    candidate = str(host or '').strip()
    if not candidate or any(ch.isspace() or ord(ch) < 32 for ch in candidate):
        raise ValueError(f'{field_name}格式无效')
    if any(bad in candidate for bad in ('@', '/', '\\', '?', '#')):
        raise ValueError(f'{field_name}包含非法字符')
    parsed = urlparse(f'https://{candidate}')
    hostname = (parsed.hostname or '').strip()
    if (
        not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ('', '/')
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f'{field_name}格式无效')

    if is_private_outbound_hosts_blocked():
        lowered = hostname.lower().rstrip('.')
        if lowered == 'localhost' or lowered.endswith('.localhost') or lowered.endswith('.internal'):
            raise ValueError(f'{field_name}不允许访问本机或内网地址')
        try:
            ip_obj = ipaddress.ip_address(lowered)
            if _is_disallowed_outbound_ip(ip_obj):
                raise ValueError(f'{field_name}不允许访问本机或内网地址')
        except ValueError as exc:
            if '不允许访问' in str(exc):
                raise
            try:
                addr_infos = socket.getaddrinfo(hostname, None)
            except OSError:
                raise ValueError(f'{field_name}域名无法解析或不允许访问')
            if not addr_infos:
                raise ValueError(f'{field_name}域名无法解析或不允许访问')
            for info in addr_infos:
                raw_ip = info[4][0]
                try:
                    resolved_ip = ipaddress.ip_address(raw_ip)
                except ValueError:
                    continue
                if _is_disallowed_outbound_ip(resolved_ip):
                    raise ValueError(f'{field_name}不允许访问本机或内网地址')

    return candidate


def validate_outbound_url(
    url: str,
    field_name: str = 'URL',
    allowed_schemes: tuple[str, ...] = ('http', 'https'),
) -> str:
    candidate = str(url or '').strip()
    if not candidate or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        raise ValueError(f'{field_name}格式无效')
    parsed = urlparse(candidate)
    if (parsed.scheme or '').lower() not in allowed_schemes or not parsed.netloc or not parsed.hostname:
        scheme_desc = '/'.join(allowed_schemes)
        raise ValueError(f'{field_name}必须是有效的 {scheme_desc} 地址')
    validate_outbound_host(parsed.hostname, field_name)
    return candidate


def validate_proxy_url_outbound(proxy_url: str, field_name: str = '代理地址') -> str:
    candidate = str(proxy_url or '').strip()
    if not candidate or candidate.lower() in {'direct', '直连'}:
        return candidate
    return validate_outbound_url(
        candidate,
        field_name=field_name,
        allowed_schemes=('http', 'https', 'socks4', 'socks5', 'socks5h'),
    )


def resolve_log_level(raw: Optional[str] = None) -> int:
    """解析 LOG_LEVEL 环境变量，非法值回退 INFO。"""
    name = (raw if raw is not None else os.getenv('LOG_LEVEL', 'INFO') or 'INFO').strip().upper()
    level = getattr(logging, name, None)
    if not isinstance(level, int):
        return logging.INFO
    return level


def configure_app_logging(target_app=None, level: Optional[int] = None) -> int:
    """按 LOG_LEVEL 配置应用与相关 logger 的全局日志级别。"""
    flask_app = target_app or app
    resolved_level = resolve_log_level() if level is None else level
    root_logger = logging.getLogger()
    root_logger.setLevel(resolved_level)
    if not root_logger.handlers:
        handler = logging.StreamHandler()
        handler.setLevel(resolved_level)
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s [%(name)s] %(message)s'
        ))
        root_logger.addHandler(handler)
    else:
        for handler in root_logger.handlers:
            handler.setLevel(resolved_level)

    flask_app.logger.setLevel(resolved_level)
    logging.getLogger('werkzeug').setLevel(resolved_level)
    return resolved_level


LOG_LEVEL = configure_app_logging(app)

# 信任代理头（适用于反向代理环境）
# 这确保 Flask 正确识别 HTTPS 请求
from werkzeug.middleware.proxy_fix import ProxyFix

class TrustedProxyFix:
    """Only accept forwarded headers from explicitly trusted immediate peers."""

    def __init__(self, application, trusted_proxies):
        self.application = application
        self.networks = tuple(
            ipaddress.ip_network(value.strip(), strict=False)
            for value in trusted_proxies.split(',') if value.strip()
        )
        self.proxy_application = ProxyFix(
            application, x_for=1, x_proto=1, x_host=1, x_prefix=1
        )

    def __call__(self, environ, start_response):
        try:
            peer = ipaddress.ip_address(environ.get('REMOTE_ADDR', ''))
        except ValueError:
            peer = None
        if peer is not None and any(peer in network for network in self.networks):
            return self.proxy_application(environ, start_response)
        return self.application(environ, start_response)


app.wsgi_app = TrustedProxyFix(app.wsgi_app, os.getenv('TRUSTED_PROXY_IPS', ''))

# 全局安全响应头 + 受控外部 API CORS
def _resolve_allowed_external_cors_origin(request_origin: str) -> str:
    raw = (os.getenv('EXTERNAL_API_CORS_ORIGINS') or '').strip()
    if not raw:
        return ''
    allowed = [item.strip() for item in raw.split(',') if item.strip()]
    if '*' in allowed:
        return '*'
    if request_origin and request_origin in allowed:
        return request_origin
    return ''


@app.after_request
def add_security_and_cors_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'no-referrer')
    response.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    response.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data:; "
        "connect-src 'self'; "
        "frame-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "object-src 'none'",
    )
    if app.config.get('SESSION_COOKIE_SECURE') or request.is_secure:
        response.headers.setdefault('Strict-Transport-Security', 'max-age=31536000; includeSubDomains')

    if request.path.startswith(('/api/', '/share/', '/extension-login/', '/login')):
        response.headers.setdefault('Cache-Control', 'no-store')
        response.headers.setdefault('Pragma', 'no-cache')

    if request.path.startswith('/api/external/'):
        allowed_origin = _resolve_allowed_external_cors_origin(request.headers.get('Origin', ''))
        if allowed_origin:
            response.headers['Access-Control-Allow-Origin'] = allowed_origin
            if allowed_origin != '*':
                response.headers.add('Vary', 'Origin')
            response.headers['Access-Control-Allow-Methods'] = 'GET, OPTIONS'
            response.headers['Access-Control-Allow-Headers'] = 'Content-Type, X-API-Key, Authorization'
            response.headers['Access-Control-Max-Age'] = '86400'
    return response

scheduler_instance = None
scheduler_lock = threading.Lock()
token_refresh_run_lock = threading.Lock()
webdav_backup_run_lock = threading.Lock()
forwarding_run_lock = threading.Lock()


# 初始化 CSRF 保护（如果可用）
if CSRF_AVAILABLE:
    csrf = CSRFProtect(app)
    # 配置 CSRF：设置有限生命周期（8 小时），避免长期固定 token
    app.config['WTF_CSRF_TIME_LIMIT'] = 28800
    app.config['WTF_CSRF_SSL_STRICT'] = app.config.get('SESSION_COOKIE_SECURE', False)
    print("CSRF protection enabled")

    # 创建CSRF排除装饰器
    def csrf_exempt(f):
        return csrf.exempt(f)
else:
    if _enforce_server_secret_policy():
        raise RuntimeError("flask-wtf is required for CSRF protection in production deployments.")
    csrf = None
    # 显式禁用CSRF保护（仅限非生产环境）
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['WTF_CSRF_CHECK_DEFAULT'] = False
    print("CSRF protection disabled")

    # 创建空装饰器
    def csrf_exempt(f):
        return f

# 登录密码配置（可以修改为你想要的密码）
LOGIN_PASSWORD = os.getenv("LOGIN_PASSWORD", "admin123")

# ==================== 配置 ====================
# Token 端点
TOKEN_URL_LIVE = "https://login.live.com/oauth20_token.srf"
TOKEN_URL_GRAPH = "https://login.microsoftonline.com/common/oauth2/v2.0/token"
TOKEN_URL_IMAP = "https://login.microsoftonline.com/consumers/oauth2/v2.0/token"

# IMAP 服务器配置
IMAP_SERVER_OLD = "outlook.office365.com"
IMAP_SERVER_NEW = "outlook.live.com"
IMAP_PORT = 993
HTTP_REQUEST_TIMEOUT = int(os.getenv("HTTP_REQUEST_TIMEOUT", "30"))
IMAP_TIMEOUT = int(os.getenv("IMAP_TIMEOUT", "45"))
DEFAULT_APP_TIMEZONE = (os.getenv("APP_TIMEZONE", "Asia/Shanghai") or "Asia/Shanghai").strip()
FALLBACK_APP_TIMEZONE = "UTC"
MAIL_FETCH_OVERALL_TIMEOUT = int(
    os.getenv("MAIL_FETCH_OVERALL_TIMEOUT", str(max(HTTP_REQUEST_TIMEOUT, IMAP_TIMEOUT) + 5))
)

try:
    with resource_path('VERSION').open('r', encoding='utf-8') as version_file:
        APP_VERSION = version_file.read().strip() or '1.0.0'
except Exception:
    APP_VERSION = '1.0.0'

REPOSITORY_OWNER = os.getenv('REPOSITORY_OWNER', 'GJ-NA')
REPOSITORY_NAME = os.getenv('REPOSITORY_NAME', 'Email-Management')
CHANGELOG_URL = os.getenv(
    'CHANGELOG_URL',
    f'https://github.com/{REPOSITORY_OWNER}/{REPOSITORY_NAME}/blob/main/CHANGELOG.md',
)
REPOSITORY_URL = os.getenv(
    'REPOSITORY_URL',
    f'https://github.com/{REPOSITORY_OWNER}/{REPOSITORY_NAME}',
)
IMAP_IDENTITY_FIELDS = {
    'name': os.getenv('IMAP_ID_NAME', 'email-management'),
    'version': os.getenv('IMAP_ID_VERSION', APP_VERSION),
    'vendor': os.getenv('IMAP_ID_VENDOR', 'email-management'),
    'support-email': os.getenv('IMAP_ID_SUPPORT_EMAIL', ''),
}

MAIL_PROVIDERS = {
    "outlook": {
        "label": "Outlook",
        "imap_host": IMAP_SERVER_NEW,
        "imap_port": 993,
        "account_type": "outlook",
    },
    "gmail": {
        "label": "Gmail",
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "account_type": "imap",
    },
    "qq": {
        "label": "QQ邮箱",
        "imap_host": "imap.qq.com",
        "imap_port": 993,
        "account_type": "imap",
    },
    "163": {
        "label": "163邮箱",
        "imap_host": "imap.163.com",
        "imap_port": 993,
        "pop3_host": "pop.163.com",
        "pop3_port": 995,
        "supports_pop3": True,
        "account_type": "imap",
    },
    "126": {
        "label": "126邮箱",
        "imap_host": "imap.126.com",
        "imap_port": 993,
        "account_type": "imap",
    },
    "yahoo": {
        "label": "Yahoo",
        "imap_host": "imap.mail.yahoo.com",
        "imap_port": 993,
        "account_type": "imap",
    },
    "aliyun": {
        "label": "阿里邮箱",
        "imap_host": "imap.aliyun.com",
        "imap_port": 993,
        "account_type": "imap",
    },
    "2925": {
        "label": "2925邮箱",
        "imap_host": "imap.2925.com",
        "imap_port": 993,
        "account_type": "imap",
    },
    "custom": {
        "label": "自定义 IMAP",
        "imap_host": "",
        "imap_port": 993,
        "account_type": "imap",
    },
}

DOMAIN_PROVIDER_MAP = {
    "outlook.com": "outlook",
    "hotmail.com": "outlook",
    "live.com": "outlook",
    "live.cn": "outlook",
    "gmail.com": "gmail",
    "googlemail.com": "gmail",
    "qq.com": "qq",
    "foxmail.com": "qq",
    "163.com": "163",
    "126.com": "126",
    "yahoo.com": "yahoo",
    "yahoo.co.jp": "yahoo",
    "yahoo.co.uk": "yahoo",
    "aliyun.com": "aliyun",
    "alimail.com": "aliyun",
    "2925.com": "2925",
}

PROVIDER_FOLDER_MAP = {
    "gmail": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["[Gmail]/Spam", "[Gmail]/垃圾邮件"],
        "deleteditems": ["[Gmail]/Trash", "[Gmail]/已删除邮件"],
    },
    "qq": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["Junk", "&V4NXPpCuTvY-"],
        "deleteditems": ["Deleted Messages", "&XfJT0ZABkK5O9g-"],
    },
    "163": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["Junk", "&V4NXPpCuTvY-"],
        "deleteditems": ["Deleted Messages", "&XfJT0ZABkK5O9g-"],
    },
    "126": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["Junk", "&V4NXPpCuTvY-"],
        "deleteditems": ["Deleted Messages", "&XfJT0ZABkK5O9g-"],
    },
    "yahoo": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["Bulk Mail", "Spam"],
        "deleteditems": ["Trash"],
    },
    "2925": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["&V4NXPnux-", "Junk", "Junk Email", "Spam", "SPAM"],
        "deleteditems": ["&XfJT0ZAB-", "Trash", "Deleted", "Deleted Items", "Deleted Messages"],
    },
    "_default": {
        "inbox": ["INBOX", "Inbox"],
        "junkemail": ["Junk", "Junk Email", "Spam", "SPAM", "Bulk Mail"],
        "deleteditems": ["Trash", "Deleted", "Deleted Items", "Deleted Messages"],
    },
}

IMAP_FOLDER_MATCH_ALIASES = {
    "inbox": {"inbox", "收件箱"},
    "junkemail": {"junk", "junk email", "spam", "bulk mail", "垃圾邮件", "垃圾箱"},
    "deleteditems": {"trash", "deleted", "deleted items", "deleted messages", "已删除邮件", "垃圾箱"},
}

# 数据库文件
DATABASE = os.getenv("DATABASE_PATH", str(default_database_path()))

INDEX_CSS_FILES = (
    'css/index/01-base.css',
    'css/index/02-navbar.css',
    'css/index/03-layout.css',
    'css/index/04-account-panel.css',
    'css/index/05-email-content.css',
    'css/index/06-modals-toast.css',
    'css/index/07-meta.css',
    'css/index/08-responsive.css',
)
INDEX_JS_FILES = (
    'js/index/01-core.js',
    'js/index/02-groups.js',
    'js/index/03-temp-emails.js',
    'js/index/04-accounts.js',
    'js/index/05-emails.js',
    'js/index/06-utils-oauth.js',
    'js/index/07-settings.js',
    'js/index/08-refresh.js',
    'js/index/09-tags.js',
    'js/index/10-batch-actions.js',
    'js/index/11-email-shares.js',
    'js/index/13-verify.js',
)

# Cloudflare Temp Email 配置
CLOUDFLARE_WORKER_DOMAIN = os.getenv("CLOUDFLARE_WORKER_DOMAIN") or os.getenv("WORKER_DOMAIN", "")
CLOUDFLARE_EMAIL_DOMAINS = os.getenv("CLOUDFLARE_EMAIL_DOMAINS") or os.getenv("EMAIL_DOMAIN", "")
CLOUDFLARE_ADMIN_PASSWORD = os.getenv("CLOUDFLARE_ADMIN_PASSWORD") or os.getenv("ADMIN_PASSWORD", "")
CLOUDFLARE_AI_USERNAME_DEFAULT_PROMPT = os.getenv(
    "CLOUDFLARE_AI_USERNAME_PROMPT",
    "Generate {count} realistic, corporate-style American email username prefixes.\n"
    "Return only a JSON array of lowercase usernames. Seed: {seed}",
)

# 临时邮箱分组 ID（系统保留）
TEMP_EMAIL_GROUP_ID = -1

# 导出验证 Token 存储（内存存储，单 worker 模式下使用）
# 格式: {user_session_id: {'token': verify_token, 'expires': timestamp}}
export_verify_tokens = {}

# OAuth 配置
OAUTH_CLIENT_ID = os.getenv("OAUTH_CLIENT_ID", "9e5f94bc-e8a4-4e73-b8be-63364c29d753")
OAUTH_REDIRECT_URI = os.getenv("OAUTH_REDIRECT_URI", "http://localhost:8080")
# Graph 委托权限（读信 / 标已读等写操作 / 基本用户信息）
OAUTH_GRAPH_SCOPES = [
    "https://graph.microsoft.com/Mail.Read",
    "https://graph.microsoft.com/Mail.ReadWrite",
    "https://graph.microsoft.com/User.Read",
]
# 手动 OAuth 助手默认走 GraphAPI（单资源，避免与 IMAP 混用触发 AADSTS70011）
OAUTH_SCOPES = [
    "offline_access",
    "https://graph.microsoft.com/Mail.Read",
    "https://graph.microsoft.com/Mail.ReadWrite",
    "https://graph.microsoft.com/User.Read",
]


def infer_provider_from_email(email_addr: str) -> str:
    if not email_addr or '@' not in email_addr:
        return 'custom'
    return DOMAIN_PROVIDER_MAP.get(email_addr.rsplit('@', 1)[-1].strip().lower(), 'custom')


def normalize_provider(provider: str, email_addr: str = '') -> str:
    provider = (provider or '').strip().lower()
    if provider == 'custom':
        inferred = infer_provider_from_email(email_addr) if email_addr else 'custom'
        if inferred == '2925':
            provider = inferred
    if provider == 'auto':
        provider = infer_provider_from_email(email_addr)
    if provider not in MAIL_PROVIDERS:
        provider = infer_provider_from_email(email_addr) if email_addr else 'outlook'
    if provider not in MAIL_PROVIDERS:
        provider = 'custom'
    return provider


def get_provider_meta(provider: str, email_addr: str = '') -> Dict[str, Any]:
    provider_key = normalize_provider(provider, email_addr)
    meta = dict(MAIL_PROVIDERS.get(provider_key, MAIL_PROVIDERS['custom']))
    meta['key'] = provider_key
    return meta


SUPPORTED_ACCOUNT_TYPES = {'outlook', 'imap', 'pop3'}


def normalize_mail_account_type(account_type: Any, provider: str = '', email_addr: str = '') -> str:
    candidate = str(account_type or '').strip().lower()
    if candidate in {'pop', 'pop3'}:
        return 'pop3'
    if candidate == 'imap':
        return 'imap'
    if candidate == 'outlook':
        return 'outlook'
    provider_default = str(
        get_provider_meta(provider, email_addr).get('account_type', 'outlook') or 'outlook'
    ).strip().lower()
    return provider_default if provider_default in SUPPORTED_ACCOUNT_TYPES else 'outlook'


def get_provider_connection_meta(provider: str, email_addr: str = '', account_type: str = 'imap') -> Dict[str, Any]:
    provider_meta = get_provider_meta(provider, email_addr)
    normalized_type = normalize_mail_account_type(account_type, provider_meta['key'], email_addr)
    if normalized_type == 'pop3':
        return {
            'host': str(provider_meta.get('pop3_host') or '').strip(),
            'port': int(provider_meta.get('pop3_port') or 995),
        }
    return {
        'host': str(provider_meta.get('imap_host') or '').strip(),
        'port': int(provider_meta.get('imap_port') or 993),
    }


def get_imap_folder_candidates(provider: str, folder: str) -> List[str]:
    provider_key = (provider or '').strip().lower() or '_default'
    folder_key = (folder or 'inbox').strip().lower()
    folder_map = PROVIDER_FOLDER_MAP.get(provider_key, PROVIDER_FOLDER_MAP['_default'])
    return folder_map.get(folder_key, PROVIDER_FOLDER_MAP['_default'].get(folder_key, ['INBOX']))


def decode_imap_utf7(value: str) -> str:
    if not value or '&' not in value:
        return value or ''
    decoded_parts = []
    index = 0
    while index < len(value):
        if value[index] != '&':
            decoded_parts.append(value[index])
            index += 1
            continue
        end = value.find('-', index + 1)
        if end == -1:
            decoded_parts.append(value[index:])
            break
        if end == index + 1:
            decoded_parts.append('&')
            index = end + 1
            continue
        encoded = value[index + 1:end].replace(',', '/')
        padding = '=' * ((4 - len(encoded) % 4) % 4)
        try:
            decoded = base64.b64decode(f'{encoded}{padding}').decode('utf-16-be')
            decoded_parts.append(decoded)
        except Exception:
            decoded_parts.append(value[index:end + 1])
        index = end + 1
    return ''.join(decoded_parts)


def normalize_imap_mailbox_name(value: str) -> str:
    text = str(value or '').strip().strip('"')
    text = re.sub(r'\s+', ' ', text)
    return text.lower()


def extract_imap_list_mailbox_name(raw_item: Any) -> str:
    if raw_item is None:
        return ''
    line = raw_item.decode('utf-8', errors='ignore') if isinstance(raw_item, (bytes, bytearray)) else str(raw_item)
    line = line.strip()
    if not line:
        return ''
    quoted_parts = re.findall(r'"((?:[^"\\]|\\.)*)"', line)
    if quoted_parts:
        return quoted_parts[-1].replace(r'\"', '"').replace(r'\\', '\\')
    return line.rsplit(' ', 1)[-1].strip('"')


def build_imap_mailbox_match_profile(mailbox_name: str) -> Dict[str, set[str]]:
    variants = []
    for candidate in [str(mailbox_name or '').strip()]:
        if candidate and candidate not in variants:
            variants.append(candidate)
        decoded_candidate = decode_imap_utf7(candidate)
        if decoded_candidate and decoded_candidate not in variants:
            variants.append(decoded_candidate)

    full_names = set()
    terminal_names = set()
    for variant in variants:
        normalized = normalize_imap_mailbox_name(variant)
        if normalized:
            full_names.add(normalized)
        terminal_segment = ''
        for segment in re.split(r'[./\\\\]+', variant):
            if normalize_imap_mailbox_name(segment):
                terminal_segment = segment
        terminal_normalized = normalize_imap_mailbox_name(terminal_segment)
        if terminal_normalized:
            terminal_names.add(terminal_normalized)
    return {'full': full_names, 'terminal': terminal_names}


def list_imap_mailboxes(mail) -> List[str]:
    try:
        status, folder_list = mail.list()
    except Exception:
        return []
    if status != 'OK' or not folder_list:
        return []

    mailboxes = []
    for raw_item in folder_list:
        mailbox_name = extract_imap_list_mailbox_name(raw_item)
        if mailbox_name and mailbox_name not in mailboxes:
            mailboxes.append(mailbox_name)
    return mailboxes


def rank_imap_listed_mailboxes(folder: str, candidates: List[str], available_folders: List[str]) -> List[str]:
    candidate_names = set()
    for candidate in candidates:
        profile = build_imap_mailbox_match_profile(candidate)
        candidate_names.update(profile['full'])
        candidate_names.update(profile['terminal'])

    alias_names = {
        normalize_imap_mailbox_name(alias)
        for alias in IMAP_FOLDER_MATCH_ALIASES.get((folder or '').strip().lower(), set())
        if normalize_imap_mailbox_name(alias)
    }

    buckets = {
        'candidate_full': [],
        'candidate_segment': [],
        'alias_full': [],
        'alias_segment': [],
    }

    for mailbox_name in available_folders:
        profile = build_imap_mailbox_match_profile(mailbox_name)
        if profile['full'] & candidate_names:
            buckets['candidate_full'].append(mailbox_name)
        elif profile['terminal'] & candidate_names:
            buckets['candidate_segment'].append(mailbox_name)
        elif profile['full'] & alias_names:
            buckets['alias_full'].append(mailbox_name)
        elif profile['terminal'] & alias_names:
            buckets['alias_segment'].append(mailbox_name)

    ranked = []
    for bucket_name in ('candidate_full', 'candidate_segment', 'alias_full', 'alias_segment'):
        for mailbox_name in buckets[bucket_name]:
            if mailbox_name not in ranked:
                ranked.append(mailbox_name)
    return ranked


# ==================== 登录速率限制 ====================

# 存储登录失败记录 {ip: {'count': int, 'last_attempt': timestamp, 'locked_until': timestamp}}
login_attempts = {}
login_attempts_lock = threading.Lock()
LOGIN_ATTEMPTS_MAX_ENTRIES = 1000

# 速率限制配置
MAX_LOGIN_ATTEMPTS = 5  # 最大失败次数
LOCKOUT_DURATION = 300  # 锁定时长（秒）- 5分钟
ATTEMPT_WINDOW = 600    # 失败计数窗口（秒）- 10分钟


def _prune_login_attempts_locked(current_time: float) -> None:
    if len(login_attempts) <= LOGIN_ATTEMPTS_MAX_ENTRIES:
        return
    expired_ips = [
        client_ip
        for client_ip, data in login_attempts.items()
        if (
            data.get('locked_until', 0) <= current_time
            and current_time - data.get('last_attempt', 0) > ATTEMPT_WINDOW
        )
    ]
    for client_ip in expired_ips:
        login_attempts.pop(client_ip, None)
    if len(login_attempts) > LOGIN_ATTEMPTS_MAX_ENTRIES:
        overflow = len(login_attempts) - LOGIN_ATTEMPTS_MAX_ENTRIES
        oldest_ips = sorted(
            login_attempts.keys(),
            key=lambda key: float(login_attempts[key].get('last_attempt', 0)),
        )[:overflow]
        for client_ip in oldest_ips:
            login_attempts.pop(client_ip, None)


_sliding_rate_buckets: Dict[str, Dict[str, List[float]]] = {}
_sliding_rate_lock = threading.Lock()


def check_sliding_window_rate_limit(
    bucket_name: str,
    key: str,
    limit: int,
    window_seconds: int,
    max_keys: int = 4000,
) -> tuple[bool, int]:
    """线程安全的滑动窗口限流器（用于共享页、外部 API 与敏感操作）。"""
    now = time.time()
    cutoff = now - window_seconds
    norm_key = str(key or 'unknown')
    with _sliding_rate_lock:
        bucket = _sliding_rate_buckets.setdefault(bucket_name, {})
        if len(bucket) > max_keys:
            stale = [k for k, stamps in bucket.items() if not stamps or stamps[-1] <= cutoff]
            for k in stale:
                bucket.pop(k, None)
            if len(bucket) > max_keys:
                overflow = len(bucket) - max_keys
                oldest = sorted(bucket.keys(), key=lambda k: bucket[k][-1] if bucket[k] else 0.0)[:overflow]
                for k in oldest:
                    bucket.pop(k, None)

        stamps = [ts for ts in bucket.get(norm_key, []) if ts > cutoff]
        if len(stamps) >= limit:
            retry_after = max(1, int(window_seconds - (now - stamps[0])))
            bucket[norm_key] = stamps
            return False, retry_after
        stamps.append(now)
        bucket[norm_key] = stamps
        return True, 0


def check_rate_limit(ip: str) -> tuple[bool, Optional[int]]:
    """
    检查 IP 是否被速率限制
    返回: (是否允许登录, 剩余锁定秒数)
    """
    current_time = time.time()

    with login_attempts_lock:
        if ip not in login_attempts:
            return True, None

        attempt_data = login_attempts[ip]

        # 检查是否在锁定期内；锁定期结束后直接清零避免二次立即锁定
        if 'locked_until' in attempt_data:
            if current_time < attempt_data['locked_until']:
                remaining = int(attempt_data['locked_until'] - current_time)
                return False, max(1, remaining)
            login_attempts.pop(ip, None)
            return True, None

        # 检查失败计数是否过期
        if current_time - attempt_data.get('last_attempt', 0) > ATTEMPT_WINDOW:
            login_attempts.pop(ip, None)
            return True, None

        # 检查失败次数
        if attempt_data.get('count', 0) >= MAX_LOGIN_ATTEMPTS:
            attempt_data['locked_until'] = current_time + LOCKOUT_DURATION
            remaining = LOCKOUT_DURATION
            return False, remaining

        return True, None


def record_login_failure(ip: str):
    """记录登录失败"""
    current_time = time.time()

    with login_attempts_lock:
        _prune_login_attempts_locked(current_time)
        if ip not in login_attempts:
            login_attempts[ip] = {'count': 1, 'last_attempt': current_time}
        else:
            attempt_data = login_attempts[ip]
            if 'locked_until' in attempt_data and current_time >= attempt_data['locked_until']:
                login_attempts[ip] = {'count': 1, 'last_attempt': current_time}
                return
            # 如果在窗口期内，增加计数
            if current_time - attempt_data.get('last_attempt', 0) <= ATTEMPT_WINDOW:
                attempt_data['count'] = attempt_data.get('count', 0) + 1
            else:
                # 重置计数
                attempt_data['count'] = 1
            attempt_data['last_attempt'] = current_time


def reset_login_attempts(ip: str):
    """重置登录失败记录（登录成功时调用）"""
    with login_attempts_lock:
        login_attempts.pop(ip, None)


# ==================== 密码安全工具 ====================

MAX_BCRYPT_PASSWORD_BYTES = 72


def validate_password_byte_length(password: str) -> Optional[str]:
    if len(str(password or '').encode('utf-8')) > MAX_BCRYPT_PASSWORD_BYTES:
        return f'密码长度不能超过 {MAX_BCRYPT_PASSWORD_BYTES} 字节'
    return None


def hash_password(password: str) -> str:
    """使用 bcrypt 哈希密码（强制校验 72 字节上限避免静默截断或 bcrypt 5.x ValueError）"""
    length_error = validate_password_byte_length(password)
    if length_error:
        raise ValueError(length_error)
    salt = bcrypt.gensalt()
    hashed = bcrypt.hashpw(password.encode('utf-8'), salt)
    return hashed.decode('utf-8')


def verify_password(password: str, hashed: str) -> bool:
    """验证密码是否匹配哈希值"""
    try:
        raw_bytes = str(password or '').encode('utf-8')
        if len(raw_bytes) > MAX_BCRYPT_PASSWORD_BYTES:
            return False
        return bcrypt.checkpw(raw_bytes, hashed.encode('utf-8'))
    except Exception:
        return False


def is_password_hashed(password: str) -> bool:
    """检查密码是否已经是 bcrypt 哈希值"""
    return password.startswith('$2b$') or password.startswith('$2a$') or password.startswith('$2y$')


# ==================== 数据加密工具 ====================

# 全局加密器实例
_cipher_suite = None


def get_encryption_key() -> bytes:
    """
    派生加密密钥：优先使用独立的 DATA_ENCRYPTION_KEY，未配置时回退至 SECRET_KEY
    使用 PBKDF2 派生 32 字节 Fernet 密钥
    """
    key_material = (os.getenv('DATA_ENCRYPTION_KEY') or '').strip() or resolve_secret_key()
    if not key_material:
        raise RuntimeError("SECRET_KEY is required for encryption")

    # 使用固定盐（因为我们需要确保重启后能解密）
    # 注意：这里使用固定盐是为了确保密钥一致性，安全性依赖于密钥强度
    salt = b'outlook_email_encryption_salt_v1'

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
    )
    key = base64.urlsafe_b64encode(kdf.derive(key_material.encode()))
    return key


def get_cipher() -> Fernet:
    """获取加密器实例（单例模式）"""
    global _cipher_suite
    if _cipher_suite is None:
        key = get_encryption_key()
        _cipher_suite = Fernet(key)
    return _cipher_suite


def encrypt_data(data: str) -> str:
    """
    加密敏感数据
    返回 base64 编码的加密字符串，带有 'enc:' 前缀标识
    """
    if not data:
        return data

    # 如果已经加密，直接返回
    if data.startswith('enc:'):
        return data

    cipher = get_cipher()
    encrypted = cipher.encrypt(data.encode('utf-8'))
    return 'enc:' + encrypted.decode('utf-8')


def decrypt_data(encrypted_data: str) -> str:
    """
    解密敏感数据
    如果数据未加密（没有 'enc:' 前缀），直接返回原始数据
    """
    if not encrypted_data:
        return encrypted_data

    # 如果没有加密标识，返回原始数据（向后兼容）
    if not encrypted_data.startswith('enc:'):
        return encrypted_data

    try:
        cipher = get_cipher()
        encrypted_bytes = encrypted_data[4:].encode('utf-8')  # 移除 'enc:' 前缀
        decrypted = cipher.decrypt(encrypted_bytes)
        return decrypted.decode('utf-8')
    except Exception as e:
        # 解密失败，可能是密钥变更或数据损坏
        import sys
        error_msg = f"Failed to decrypt data: {str(e)}"
        print(f"[ERROR] {error_msg}", file=sys.stderr)
        print(f"[ERROR] Data preview: {encrypted_data[:50]}...", file=sys.stderr)
        print("[ERROR] This usually means SECRET_KEY has changed or data is corrupted", file=sys.stderr)
        raise RuntimeError(error_msg)


def is_encrypted(data: str) -> bool:
    """检查数据是否已加密"""
    return data and data.startswith('enc:')


# ==================== 错误处理工具 ====================

def generate_trace_id() -> str:
    return uuid.uuid4().hex


def sanitize_error_details(details: Optional[str]) -> str:
    if not details:
        return ""
    sanitized = str(details)
    patterns = [
        (r'(?i)(\b(?:https?|socks4|socks5h?)://)[^/\s:@]+:[^@\s/]+@', r'\1***:***@'),
        (r'(?i)(bearer\s+)[^\s"\'&,;]+', r'\1***'),
        (r'(?i)(refresh_token|access_token|verify_token|api_key|apikey|x-api-key|x-admin-auth|token|password|passwd|secret)\s*[:=]\s*"?[^\s"\'&,;]+"?', r'\1=***'),
        (r'(?i)("(?:refresh_token|access_token|password|api_key|client_secret|verify_token|x-admin-auth)"\s*:\s*")[^"]+("?)', r'\1***\2'),
        (r'(?i)(client_secret|refresh_token|access_token|api_key|apikey|verify_token)=[^&\s]+', r'\1=***'),
    ]
    for pattern, repl in patterns:
        sanitized = re.sub(pattern, repl, sanitized)
    return sanitized


def build_error_payload(
    code: str,
    message: str,
    err_type: str = "Error",
    status: int = 500,
    details: Any = None,
    trace_id: Optional[str] = None
) -> Dict[str, Any]:
    if details is not None and not isinstance(details, str):
        try:
            details = json.dumps(details, ensure_ascii=True)
        except Exception:
            details = str(details)
    sanitized_details = sanitize_error_details(details) if details else ""
    trace_id_value = trace_id or generate_trace_id()
    payload = {
        "code": code,
        "message": message,
        "type": err_type,
        "status": status,
        "details": sanitized_details,
        "trace_id": trace_id_value
    }
    try:
        app.logger.error(
            "trace_id=%s code=%s status=%s type=%s details=%s",
            trace_id_value,
            code,
            status,
            err_type,
            sanitized_details
        )
    except Exception:
        pass
    return payload


def get_response_details(response: requests.Response) -> Any:
    try:
        return response.json()
    except Exception:
        return response.text or response.reason


# ==================== 数据库操作 ====================

def get_db():
    """获取数据库连接"""
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE, timeout=30)
        db.execute('PRAGMA foreign_keys = ON')
        db.execute('PRAGMA busy_timeout = 30000')
        db.row_factory = sqlite3.Row
    return db


@app.teardown_appcontext
def close_connection(exception):
    """关闭数据库连接"""
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()


def get_index_columns(cursor, index_name: str) -> List[str]:
    return [
        row[2]
        for row in cursor.execute(f'PRAGMA index_info({index_name})').fetchall()
        if row[2]
    ]


def ensure_index_columns(cursor, index_name: str, table_name: str,
                         expected_columns: List[str], create_sql: str) -> None:
    """仅当索引缺失或列顺序变化时重建索引，避免每次启动都 DROP/CREATE。"""
    indexes = {
        row[1]
        for row in cursor.execute(f'PRAGMA index_list({table_name})').fetchall()
    }
    if index_name in indexes and get_index_columns(cursor, index_name) == expected_columns:
        return
    cursor.execute(f'DROP INDEX IF EXISTS {index_name}')
    cursor.execute(create_sql)


def normalize_group_sort_orders_on_startup(cursor) -> None:
    """启动时归一化分组顺序，但保留已有自定义顺序。"""
    cursor.execute(
        '''
        SELECT DISTINCT parent_id
        FROM groups
        '''
    )
    parent_ids = [row[0] for row in cursor.fetchall()]

    for parent_id in parent_ids:
        if parent_id is None:
            parent_filter = 'parent_id IS NULL'
            params = ()
        else:
            parent_filter = 'parent_id = ?'
            params = (parent_id,)

        cursor.execute(
            f'''
            SELECT id, name, sort_order
            FROM groups
            WHERE {parent_filter}
            ORDER BY
                CASE WHEN name = '临时邮箱' THEN 0 ELSE 1 END,
                CASE
                    WHEN name = '临时邮箱' THEN 0
                    WHEN COALESCE(sort_order, 0) > 0 THEN sort_order
                    ELSE 2147483647
                END,
                id
            ''',
            params
        )
        group_rows = cursor.fetchall()

        next_sort_order = 1
        for group_id, group_name, sort_order in group_rows:
            target_sort_order = 0 if group_name == '临时邮箱' else next_sort_order
            if group_name != '临时邮箱':
                next_sort_order += 1
            if sort_order != target_sort_order:
                cursor.execute(
                    'UPDATE groups SET sort_order = ? WHERE id = ?',
                    (target_sort_order, group_id)
                )

    cursor.execute(
        '''
        UPDATE groups
        SET parent_id = NULL, level = 1
        WHERE name = '临时邮箱' OR is_system = 1
        '''
    )


def init_db():
    """初始化数据库"""
    if app.config.get('TESTING') and 'clear_mail_runtime_caches' in globals():
        clear_mail_runtime_caches()
    conn = sqlite3.connect(DATABASE, timeout=30)
    conn.execute('PRAGMA foreign_keys = ON')
    conn.execute('PRAGMA busy_timeout = 30000')
    try:
        conn.execute('PRAGMA journal_mode = WAL')
    except sqlite3.OperationalError:
        pass
    cursor = conn.cursor()
    
    # 创建设置表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # 创建分组表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            description TEXT,
            color TEXT DEFAULT '#1a1a1a',
            sort_order INTEGER DEFAULT 0,
            is_system INTEGER DEFAULT 0,
            parent_id INTEGER DEFAULT NULL,
            level INTEGER DEFAULT 1 CHECK(level IN (1,2,3)),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(parent_id) REFERENCES groups(id)
        )
    ''')
    
    # 创建邮箱账号表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password TEXT,
            client_id TEXT DEFAULT '',
            refresh_token TEXT DEFAULT '',
            group_id INTEGER,
            sort_order INTEGER DEFAULT 0,
            remark TEXT,
            status TEXT DEFAULT 'active',
            account_type TEXT DEFAULT 'outlook',
            provider TEXT DEFAULT 'outlook',
            authorizationtype TEXT DEFAULT '',
            imap_host TEXT,
            imap_port INTEGER DEFAULT 993,
            imap_password TEXT,
            forward_enabled INTEGER DEFAULT 0,
            forward_last_checked_at TIMESTAMP,
            proxy_url TEXT DEFAULT '',
            fallback_proxy_url_1 TEXT DEFAULT '',
            fallback_proxy_url_2 TEXT DEFAULT '',
            last_refresh_at TIMESTAMP,
            last_refresh_status TEXT DEFAULT 'never',
            last_refresh_error TEXT,
            refresh_token_updated_at TIMESTAMP,
            last_verify_at TIMESTAMP,
            verify_status TEXT DEFAULT 'unknown',
            verify_imap_status TEXT DEFAULT 'not_run',
            verify_error TEXT,
            verify_latency_ms INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (group_id) REFERENCES groups (id)
        )
    ''')
    
    # 创建临时邮箱表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS temp_emails (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            status TEXT DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS cloudflare_channels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            worker_domain TEXT NOT NULL,
            email_domains TEXT DEFAULT '',
            admin_password TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            is_default INTEGER DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute("PRAGMA table_info(cloudflare_channels)")
    cloudflare_channel_columns = cursor.fetchall()
    cloudflare_email_domain_column = next(
        (column for column in cloudflare_channel_columns if column[1] == 'email_domains'),
        None,
    )
    if cloudflare_email_domain_column and int(cloudflare_email_domain_column[3]) == 1:
        cursor.execute('ALTER TABLE cloudflare_channels RENAME TO cloudflare_channels_old')
        cursor.execute('''
            CREATE TABLE cloudflare_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                worker_domain TEXT NOT NULL,
                email_domains TEXT DEFAULT '',
                admin_password TEXT NOT NULL,
                enabled INTEGER DEFAULT 1,
                is_default INTEGER DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        cursor.execute('''
            INSERT INTO cloudflare_channels
            (id, name, worker_domain, email_domains, admin_password, enabled, is_default, created_at, updated_at)
            SELECT id, name, worker_domain, COALESCE(email_domains, ''), admin_password, enabled, is_default, created_at, updated_at
            FROM cloudflare_channels_old
        ''')
        cursor.execute('DROP TABLE cloudflare_channels_old')

    cursor.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_cloudflare_channels_single_default
        ON cloudflare_channels(is_default)
        WHERE is_default = 1
    ''')

    cursor.execute('''
        SELECT LOWER(name) AS normalized_name
        FROM cloudflare_channels
        GROUP BY LOWER(name)
        HAVING COUNT(*) > 1
    ''')
    for conflict in cursor.fetchall():
        normalized_name = conflict[0]
        conflict_rows = cursor.execute(
            '''
            SELECT id, name
            FROM cloudflare_channels
            WHERE LOWER(name) = ?
            ORDER BY id
            ''',
            (normalized_name,)
        ).fetchall()
        used_names = {
            str(row[0] or '').strip().lower()
            for row in cursor.execute('SELECT name FROM cloudflare_channels').fetchall()
        }
        for duplicate_row in conflict_rows[1:]:
            channel_id = duplicate_row[0]
            base_name = str(duplicate_row[1] or '').strip() or f'cloudflare-{channel_id}'
            candidate = f'{base_name}-{channel_id}'
            counter = 2
            while candidate.lower() in used_names:
                candidate = f'{base_name}-{channel_id}-{counter}'
                counter += 1
            cursor.execute(
                'UPDATE cloudflare_channels SET name = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?',
                (candidate, channel_id),
            )
            used_names.add(candidate.lower())

    cursor.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS idx_cloudflare_channels_name_lower
        ON cloudflare_channels(LOWER(name))
    ''')
    
    # 创建临时邮件表（存储从 GPTMail 获取的邮件）
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS temp_email_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message_id TEXT UNIQUE NOT NULL,
            email_address TEXT NOT NULL,
            from_address TEXT,
            subject TEXT,
            content TEXT,
            html_content TEXT,
            has_html INTEGER DEFAULT 0,
            timestamp INTEGER,
            raw_content TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (email_address) REFERENCES temp_emails (email)
        )
    ''')

    # 创建账号刷新记录表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS account_refresh_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            account_email TEXT NOT NULL,
            refresh_type TEXT DEFAULT 'manual',
            status TEXT NOT NULL,
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS token_refresh_state (
            scope_key TEXT PRIMARY KEY,
            trigger_type TEXT DEFAULT '',
            status TEXT DEFAULT 'idle',
            started_at TIMESTAMP,
            finished_at TIMESTAMP,
            total_count INTEGER DEFAULT 0,
            success_count INTEGER DEFAULT 0,
            failed_count INTEGER DEFAULT 0,
            error_summary TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS forward_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            message_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(account_id, message_id, channel),
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )
    ''')

    # 创建普通邮箱本地保留邮件表（列表元数据 + 已缓存正文）
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS retained_normal_mail_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            folder TEXT NOT NULL DEFAULT 'inbox',
            provider_message_id TEXT NOT NULL,
            id_mode TEXT NOT NULL DEFAULT '',
            subject TEXT DEFAULT '无主题',
            sender TEXT DEFAULT '未知',
            recipients TEXT DEFAULT '',
            cc TEXT DEFAULT '',
            received_at TEXT DEFAULT '',
            received_at_sort REAL DEFAULT 0,
            is_read INTEGER NOT NULL DEFAULT 0,
            has_attachments INTEGER NOT NULL DEFAULT 0,
            body_preview TEXT DEFAULT '',
            body TEXT,
            body_type TEXT DEFAULT 'text',
            attachments_json TEXT DEFAULT '[]',
            list_cached INTEGER NOT NULL DEFAULT 1,
            body_cached INTEGER NOT NULL DEFAULT 0,
            list_cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            body_cached_at TIMESTAMP,
            last_synced_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS forwarding_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            account_email TEXT NOT NULL,
            message_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            status TEXT NOT NULL,
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )
    ''')

    cursor.execute('''
        CREATE TABLE IF NOT EXISTS email_share_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            token_hash TEXT UNIQUE NOT NULL,
            token_encrypted TEXT NOT NULL,
            expires_at TIMESTAMP,
            never_expires INTEGER NOT NULL DEFAULT 0,
            revoked_at TIMESTAMP,
            last_accessed_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_email_share_links_account
        ON email_share_links(account_id, created_at)
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_email_share_links_status
        ON email_share_links(revoked_at, expires_at, never_expires)
    ''')

    # 创建审计日志表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT,
            user_ip TEXT,
            details TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 创建标签表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            color TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 创建账号标签关联表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS account_tags (
            account_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (account_id, tag_id),
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE,
            FOREIGN KEY (tag_id) REFERENCES tags (id) ON DELETE CASCADE
        )
    ''')

    # 创建临时邮箱标签关联表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS temp_email_tags (
            temp_email_id INTEGER NOT NULL,
            tag_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (temp_email_id, tag_id),
            FOREIGN KEY (temp_email_id) REFERENCES temp_emails (id) ON DELETE CASCADE,
            FOREIGN KEY (tag_id) REFERENCES tags (id) ON DELETE CASCADE
        )
    ''')

    # 创建账号别名表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS account_aliases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL,
            alias_email TEXT UNIQUE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (account_id) REFERENCES accounts (id) ON DELETE CASCADE
        )
    ''')

    # 创建项目表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            project_key TEXT UNIQUE NOT NULL,
            description TEXT DEFAULT '',
            scope_mode TEXT NOT NULL DEFAULT 'all',
            use_alias_email INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            last_scope_synced_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 创建项目分组范围表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS project_group_scopes (
            project_id INTEGER NOT NULL,
            group_id INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (project_id, group_id)
        )
    ''')

    # 创建项目账号关系表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS project_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            account_id INTEGER,
            normalized_email TEXT NOT NULL,
            email_snapshot TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'toClaim',
            deleted_from_status TEXT DEFAULT '',
            source_group_id INTEGER,
            caller_id TEXT DEFAULT '',
            task_id TEXT DEFAULT '',
            claim_token TEXT,
            claimed_at TIMESTAMP,
            lease_expires_at TIMESTAMP,
            last_result TEXT DEFAULT '',
            last_result_detail TEXT DEFAULT '',
            claim_count INTEGER NOT NULL DEFAULT 0,
            first_claimed_at TIMESTAMP,
            last_claimed_at TIMESTAMP,
            done_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(project_id, normalized_email)
        )
    ''')

    # 创建项目账号事件表
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS project_account_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id INTEGER NOT NULL,
            account_id INTEGER,
            normalized_email TEXT NOT NULL,
            project_account_id INTEGER,
            action TEXT NOT NULL,
            from_status TEXT,
            to_status TEXT,
            caller_id TEXT DEFAULT '',
            task_id TEXT DEFAULT '',
            claim_token TEXT,
            detail TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_project_accounts_project_status
        ON project_accounts(project_id, status)
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_project_accounts_project_lease
        ON project_accounts(project_id, lease_expires_at)
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_project_accounts_account_id
        ON project_accounts(account_id)
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_project_accounts_project_email
        ON project_accounts(project_id, normalized_email)
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_project_group_scopes_group_id
        ON project_group_scopes(group_id)
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_project_events_project_created
        ON project_account_events(project_id, created_at)
    ''')

    # 外部上传的 Outlook 账号暂存表（账号/密码/是否授权，独立于 accounts）
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS outlook_upload_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            is_authorized INTEGER DEFAULT 0,
            status TEXT DEFAULT 'active',
            remark TEXT DEFAULT '',
            source TEXT DEFAULT 'external_api',
            group_id INTEGER DEFAULT 1,
            proxy_url TEXT DEFAULT '',
            tag_ids TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_outlook_upload_email
        ON outlook_upload_accounts(email)
    ''')
    cursor.execute("PRAGMA table_info(outlook_upload_accounts)")
    upload_columns = [col[1] for col in cursor.fetchall()]
    if 'group_id' not in upload_columns:
        cursor.execute('ALTER TABLE outlook_upload_accounts ADD COLUMN group_id INTEGER DEFAULT 1')
    if 'proxy_url' not in upload_columns:
        cursor.execute("ALTER TABLE outlook_upload_accounts ADD COLUMN proxy_url TEXT DEFAULT ''")
    if 'tag_ids' not in upload_columns:
        cursor.execute("ALTER TABLE outlook_upload_accounts ADD COLUMN tag_ids TEXT DEFAULT ''")

    # 检查并添加缺失的列（数据库迁移）
    cursor.execute("PRAGMA table_info(accounts)")
    columns = [col[1] for col in cursor.fetchall()]

    if 'group_id' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN group_id INTEGER DEFAULT 1')
    if 'sort_order' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN sort_order INTEGER DEFAULT 0')
    if 'remark' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN remark TEXT')
    if 'status' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN status TEXT DEFAULT 'active'")
    if 'updated_at' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP')
    if 'last_refresh_at' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN last_refresh_at TIMESTAMP')
    if 'last_refresh_status' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN last_refresh_status TEXT DEFAULT 'never'")
    if 'last_refresh_error' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN last_refresh_error TEXT')
    if 'refresh_token_updated_at' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN refresh_token_updated_at TIMESTAMP')
    if 'account_type' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN account_type TEXT DEFAULT 'outlook'")
    if 'provider' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN provider TEXT DEFAULT 'outlook'")
    if 'authorizationtype' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN authorizationtype TEXT DEFAULT ''")
    if 'imap_host' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN imap_host TEXT')
    if 'imap_port' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN imap_port INTEGER DEFAULT 993')
    if 'imap_password' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN imap_password TEXT')
    if 'forward_enabled' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN forward_enabled INTEGER DEFAULT 0')
    if 'forward_last_checked_at' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN forward_last_checked_at TIMESTAMP')
    if 'proxy_url' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN proxy_url TEXT')
    if 'fallback_proxy_url_1' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN fallback_proxy_url_1 TEXT')
    if 'fallback_proxy_url_2' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN fallback_proxy_url_2 TEXT')
    if 'last_verify_at' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN last_verify_at TIMESTAMP')
    if 'verify_status' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN verify_status TEXT DEFAULT 'unknown'")
    if 'verify_imap_status' not in columns:
        cursor.execute("ALTER TABLE accounts ADD COLUMN verify_imap_status TEXT DEFAULT 'not_run'")
    if 'verify_error' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN verify_error TEXT')
    if 'verify_latency_ms' not in columns:
        cursor.execute('ALTER TABLE accounts ADD COLUMN verify_latency_ms INTEGER')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_verify_status
        ON accounts(verify_status)
    ''')
    
    # 检查 groups 表是否有 is_system 列
    cursor.execute("PRAGMA table_info(groups)")
    group_columns = [col[1] for col in cursor.fetchall()]
    if 'sort_order' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN sort_order INTEGER DEFAULT 0')
    if 'is_system' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN is_system INTEGER DEFAULT 0')
    if 'proxy_url' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN proxy_url TEXT')
    if 'fallback_proxy_url_1' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN fallback_proxy_url_1 TEXT')
    if 'fallback_proxy_url_2' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN fallback_proxy_url_2 TEXT')
    if 'parent_id' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN parent_id INTEGER DEFAULT NULL')
    if 'level' not in group_columns:
        cursor.execute('ALTER TABLE groups ADD COLUMN level INTEGER DEFAULT 1')
    cursor.execute('''
        UPDATE groups
        SET parent_id = NULL,
            level = COALESCE(NULLIF(level, 0), 1)
        WHERE parent_id IS NULL
    ''')

    # 检查 temp_emails 表是否有 DuckMail 相关列
    cursor.execute("PRAGMA table_info(temp_emails)")
    temp_columns = [col[1] for col in cursor.fetchall()]
    if 'provider' not in temp_columns:
        cursor.execute("ALTER TABLE temp_emails ADD COLUMN provider TEXT DEFAULT 'gptmail'")
    if 'duckmail_token' not in temp_columns:
        cursor.execute('ALTER TABLE temp_emails ADD COLUMN duckmail_token TEXT')
    if 'duckmail_account_id' not in temp_columns:
        cursor.execute('ALTER TABLE temp_emails ADD COLUMN duckmail_account_id TEXT')
    if 'duckmail_password' not in temp_columns:
        cursor.execute('ALTER TABLE temp_emails ADD COLUMN duckmail_password TEXT')
    if 'cloudflare_jwt' not in temp_columns:
        cursor.execute('ALTER TABLE temp_emails ADD COLUMN cloudflare_jwt TEXT')
    if 'cloudflare_address_id' not in temp_columns:
        cursor.execute('ALTER TABLE temp_emails ADD COLUMN cloudflare_address_id TEXT')
    if 'cloudflare_channel_id' not in temp_columns:
        cursor.execute('ALTER TABLE temp_emails ADD COLUMN cloudflare_channel_id INTEGER')

    cursor.execute("PRAGMA table_info(retained_normal_mail_messages)")
    retained_normal_mail_columns = {row[1] for row in cursor.fetchall()}
    if 'received_at_sort' not in retained_normal_mail_columns:
        cursor.execute('ALTER TABLE retained_normal_mail_messages ADD COLUMN received_at_sort REAL DEFAULT 0')

    cursor.execute("PRAGMA table_info(project_accounts)")
    project_account_columns = [col[1] for col in cursor.fetchall()]
    if project_account_columns:
        if 'account_id' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN account_id INTEGER')
        if 'normalized_email' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN normalized_email TEXT DEFAULT ''")
        if 'email_snapshot' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN email_snapshot TEXT DEFAULT ''")
        if 'status' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN status TEXT DEFAULT 'toClaim'")
        if 'deleted_from_status' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN deleted_from_status TEXT DEFAULT ''")
        if 'source_group_id' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN source_group_id INTEGER')
        if 'caller_id' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN caller_id TEXT DEFAULT ''")
        if 'task_id' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN task_id TEXT DEFAULT ''")
        if 'claim_token' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN claim_token TEXT')
        if 'claimed_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN claimed_at TIMESTAMP')
        if 'lease_expires_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN lease_expires_at TIMESTAMP')
        if 'last_result' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN last_result TEXT DEFAULT ''")
        if 'last_result_detail' not in project_account_columns:
            cursor.execute("ALTER TABLE project_accounts ADD COLUMN last_result_detail TEXT DEFAULT ''")
        if 'claim_count' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN claim_count INTEGER DEFAULT 0')
        if 'first_claimed_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN first_claimed_at TIMESTAMP')
        if 'last_claimed_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN last_claimed_at TIMESTAMP')
        if 'done_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN done_at TIMESTAMP')
        if 'created_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP')
        if 'updated_at' not in project_account_columns:
            cursor.execute('ALTER TABLE project_accounts ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP')

    cursor.execute("PRAGMA table_info(projects)")
    project_columns = [col[1] for col in cursor.fetchall()]
    if project_columns:
        if 'use_alias_email' not in project_columns:
            cursor.execute('ALTER TABLE projects ADD COLUMN use_alias_email INTEGER NOT NULL DEFAULT 0')

    cursor.execute("PRAGMA table_info(project_account_events)")
    project_event_columns = [col[1] for col in cursor.fetchall()]
    if project_event_columns:
        if 'account_id' not in project_event_columns:
            cursor.execute('ALTER TABLE project_account_events ADD COLUMN account_id INTEGER')
        if 'normalized_email' not in project_event_columns:
            cursor.execute("ALTER TABLE project_account_events ADD COLUMN normalized_email TEXT DEFAULT ''")
        if 'project_account_id' not in project_event_columns:
            cursor.execute('ALTER TABLE project_account_events ADD COLUMN project_account_id INTEGER')
        if 'action' not in project_event_columns:
            cursor.execute("ALTER TABLE project_account_events ADD COLUMN action TEXT DEFAULT ''")
        if 'from_status' not in project_event_columns:
            cursor.execute('ALTER TABLE project_account_events ADD COLUMN from_status TEXT')
        if 'to_status' not in project_event_columns:
            cursor.execute('ALTER TABLE project_account_events ADD COLUMN to_status TEXT')
        if 'caller_id' not in project_event_columns:
            cursor.execute("ALTER TABLE project_account_events ADD COLUMN caller_id TEXT DEFAULT ''")
        if 'task_id' not in project_event_columns:
            cursor.execute("ALTER TABLE project_account_events ADD COLUMN task_id TEXT DEFAULT ''")
        if 'claim_token' not in project_event_columns:
            cursor.execute('ALTER TABLE project_account_events ADD COLUMN claim_token TEXT')
        if 'detail' not in project_event_columns:
            cursor.execute("ALTER TABLE project_account_events ADD COLUMN detail TEXT DEFAULT ''")
        if 'created_at' not in project_event_columns:
            cursor.execute('ALTER TABLE project_account_events ADD COLUMN created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP')
    
    # 创建默认分组
    cursor.execute('''
        INSERT OR IGNORE INTO groups (name, description, color)
        VALUES ('默认分组', '未分组的邮箱', '#666666')
    ''')
    
    # 创建临时邮箱分组（系统分组）
    cursor.execute('''
        INSERT OR IGNORE INTO groups (name, description, color, is_system)
        VALUES ('临时邮箱', 'Cloudflare 临时邮箱服务', '#00bcf2', 1)
    ''')
    cursor.execute("UPDATE groups SET parent_id = NULL, level = 1 WHERE name IN ('默认分组', '临时邮箱')")

    # 归一化分组排序值，临时邮箱固定在最前，其他分组保留已有相对顺序。
    normalize_group_sort_orders_on_startup(cursor)

    # 补齐旧版本已打标签账号的默认自定义排序值，不覆盖用户已有的手动排序值。
    cursor.execute('''
        UPDATE accounts
        SET sort_order = 1
        WHERE COALESCE(sort_order, 0) = 0
          AND EXISTS (
              SELECT 1
              FROM account_tags
              WHERE account_tags.account_id = accounts.id
          )
    ''')
    
    # 初始化默认设置
    # 检查是否已有密码设置
    cursor.execute("SELECT value FROM settings WHERE key = 'login_password'")
    existing_password = cursor.fetchone()

    if existing_password:
        # 如果存在密码但是明文，则迁移为哈希
        password_value = existing_password[0]
        if not is_password_hashed(password_value):
            hashed_password = hash_password(password_value)
            cursor.execute('''
                UPDATE settings SET value = ? WHERE key = 'login_password'
            ''', (hashed_password,))
    else:
        # 首次初始化，哈希默认密码（非打包生产服务器禁止弱默认/占位符密码）
        if _enforce_server_secret_policy() and (_is_placeholder_secret(LOGIN_PASSWORD) or len(LOGIN_PASSWORD) < 8):
            raise RuntimeError(
                "Refusing to initialize production database with a placeholder or weak LOGIN_PASSWORD. "
                "Please set a strong LOGIN_PASSWORD environment variable (at least 8 characters)."
            )
        hashed_password = hash_password(LOGIN_PASSWORD)
        cursor.execute('''
            INSERT INTO settings (key, value)
            VALUES ('login_password', ?)
        ''', (hashed_password,))

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_worker_domain', ?)
    ''', (CLOUDFLARE_WORKER_DOMAIN,))

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_email_domains', ?)
    ''', (CLOUDFLARE_EMAIL_DOMAINS,))

    encrypted_cf_admin_pw = encrypt_data(CLOUDFLARE_ADMIN_PASSWORD) if CLOUDFLARE_ADMIN_PASSWORD else ''
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_admin_password', ?)
    ''', (encrypted_cf_admin_pw,))
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_ai_username_enabled', 'false')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_ai_username_api_url', '')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_ai_username_model', '')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_ai_username_api_key', '')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('cloudflare_ai_username_prompt', ?)
    ''', (CLOUDFLARE_AI_USERNAME_DEFAULT_PROMPT,))

    cursor.execute('SELECT COUNT(*) FROM cloudflare_channels')
    cloudflare_channel_count = cursor.fetchone()[0]
    if cloudflare_channel_count == 0:
        legacy_worker_row = cursor.execute(
            "SELECT value FROM settings WHERE key = 'cloudflare_worker_domain'"
        ).fetchone()
        legacy_domains_row = cursor.execute(
            "SELECT value FROM settings WHERE key = 'cloudflare_email_domains'"
        ).fetchone()
        legacy_password_row = cursor.execute(
            "SELECT value FROM settings WHERE key = 'cloudflare_admin_password'"
        ).fetchone()
        legacy_worker_domain = str(legacy_worker_row[0] if legacy_worker_row and legacy_worker_row[0] is not None else '').strip()
        legacy_email_domains = str(legacy_domains_row[0] if legacy_domains_row and legacy_domains_row[0] is not None else '').strip()
        legacy_admin_password_raw = str(legacy_password_row[0] if legacy_password_row and legacy_password_row[0] is not None else '').strip()
        legacy_admin_password = (
            decrypt_data(legacy_admin_password_raw)
            if legacy_admin_password_raw and is_encrypted(legacy_admin_password_raw)
            else legacy_admin_password_raw
        )
        if legacy_worker_domain and legacy_admin_password:
            cursor.execute(
                '''
                INSERT INTO cloudflare_channels
                (name, worker_domain, email_domains, admin_password, enabled, is_default)
                VALUES (?, ?, ?, ?, 1, 1)
                ''',
                (
                    'default',
                    legacy_worker_domain,
                    legacy_email_domains,
                    encrypt_data(legacy_admin_password),
                )
            )

    cursor.execute(
        '''
        SELECT id FROM cloudflare_channels
        WHERE is_default = 1
        ORDER BY id
        LIMIT 1
        '''
    )
    default_cloudflare_channel = cursor.fetchone()
    if default_cloudflare_channel:
        cursor.execute(
            '''
            UPDATE temp_emails
            SET cloudflare_channel_id = ?
            WHERE provider = 'cloudflare'
              AND (cloudflare_channel_id IS NULL OR cloudflare_channel_id = '')
            ''',
            (default_cloudflare_channel[0],)
        )


    # 初始化刷新配置
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('refresh_interval_days', '30')
    ''')

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('refresh_delay_seconds', '5')
    ''')

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('refresh_cron', '0 2 * * *')
    ''')

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('use_cron_schedule', 'false')
    ''')

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('enable_scheduled_refresh', 'true')
    ''')

    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('app_timezone', ?)
    ''', (DEFAULT_APP_TIMEZONE or 'Asia/Shanghai',))
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('show_account_created_at', 'true')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('show_account_sort_order', 'false')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('show_group_id', 'true')
    ''')
    cursor.execute('''
        INSERT OR IGNORE INTO settings (key, value)
        VALUES ('normal_mail_local_retention_enabled', 'false')
    ''')
    # 创建索引以优化查询性能
    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_last_refresh_at
        ON accounts(last_refresh_at)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_last_refresh_status
        ON accounts(last_refresh_status)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_status
        ON accounts(status)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_sort_order
        ON accounts(sort_order)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_group_created
        ON accounts(group_id, created_at)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_group_sort_order
        ON accounts(group_id, sort_order)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_group_email
        ON accounts(group_id, email)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_group_email_nocase
        ON accounts(group_id, email COLLATE NOCASE)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_groups_parent_id
        ON groups(parent_id)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_account_refresh_logs_account_id
        ON account_refresh_logs(account_id)
    ''')

    cursor.execute('''
        INSERT OR IGNORE INTO token_refresh_state (
            scope_key, trigger_type, status, total_count, success_count, failed_count, updated_at
        )
        VALUES ('all_outlook', '', 'idle', 0, 0, 0, CURRENT_TIMESTAMP)
    ''')

    cursor.execute('''
        UPDATE accounts
        SET last_refresh_status = COALESCE(
            NULLIF(last_refresh_status, ''),
            (
                SELECT l.status
                FROM account_refresh_logs l
                WHERE l.account_id = accounts.id
                ORDER BY l.created_at DESC, l.id DESC
                LIMIT 1
            ),
            CASE
                WHEN last_refresh_at IS NOT NULL THEN 'success'
                ELSE 'never'
            END
        )
        WHERE last_refresh_status IS NULL OR last_refresh_status = ''
    ''')

    cursor.execute('''
        UPDATE accounts
        SET last_refresh_error = (
            SELECT l.error_message
            FROM account_refresh_logs l
            WHERE l.account_id = accounts.id
            ORDER BY l.created_at DESC, l.id DESC
            LIMIT 1
        )
        WHERE COALESCE(last_refresh_status, 'never') = 'failed'
          AND (last_refresh_error IS NULL OR last_refresh_error = '')
          AND EXISTS (
              SELECT 1
              FROM account_refresh_logs l
              WHERE l.account_id = accounts.id
          )
    ''')

    cursor.execute('''
        UPDATE accounts
        SET last_refresh_error = NULL
        WHERE COALESCE(last_refresh_status, 'never') != 'failed'
          AND last_refresh_error IS NOT NULL
    ''')

    cursor.execute('''
        UPDATE accounts
        SET last_refresh_at = (
            SELECT l.created_at
            FROM account_refresh_logs l
            WHERE l.account_id = accounts.id
            ORDER BY l.created_at DESC, l.id DESC
            LIMIT 1
        )
        WHERE EXISTS (
            SELECT 1
            FROM account_refresh_logs l
            WHERE l.account_id = accounts.id
        )
          AND (
              last_refresh_at IS NULL OR
              last_refresh_at < (
                  SELECT l.created_at
                  FROM account_refresh_logs l
                  WHERE l.account_id = accounts.id
                  ORDER BY l.created_at DESC, l.id DESC
                  LIMIT 1
              )
          )
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_accounts_forward_enabled
        ON accounts(forward_enabled)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_forward_logs_lookup
        ON forward_logs(account_id, message_id, channel)
    ''')

    cursor.execute('''
        CREATE UNIQUE INDEX IF NOT EXISTS ux_retained_normal_mail_messages_key
        ON retained_normal_mail_messages(account_id, folder, provider_message_id, id_mode)
    ''')

    ensure_index_columns(
        cursor,
        'idx_retained_normal_mail_messages_list',
        'retained_normal_mail_messages',
        ['account_id', 'folder', 'received_at_sort', 'id'],
        '''
        CREATE INDEX idx_retained_normal_mail_messages_list
        ON retained_normal_mail_messages(account_id, folder, received_at_sort DESC, id DESC)
        '''
    )

    ensure_index_columns(
        cursor,
        'idx_retained_normal_mail_messages_body_cache',
        'retained_normal_mail_messages',
        ['account_id', 'folder', 'body_cached', 'received_at_sort'],
        '''
        CREATE INDEX idx_retained_normal_mail_messages_body_cache
        ON retained_normal_mail_messages(account_id, folder, body_cached, received_at_sort DESC)
        '''
    )

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_forwarding_logs_account_created
        ON forwarding_logs(account_id, created_at)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_forwarding_logs_status_created
        ON forwarding_logs(status, created_at)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_account_aliases_account_id
        ON account_aliases(account_id)
    ''')

    cursor.execute('''
        CREATE INDEX IF NOT EXISTS idx_account_aliases_email
        ON account_aliases(alias_email)
    ''')

    # 回填历史保留邮件的规范化排序时间，保持旧数据库升级后分页顺序稳定。
    backfill_retained_normal_mail_received_at_sort(conn)

    # 迁移现有明文数据为加密数据
    migrate_sensitive_data(conn)

    conn.commit()
    conn.close()



def backfill_retained_normal_mail_received_at_sort(conn) -> int:
    """为旧保留邮件行回填可排序时间戳；事务提交由调用方负责。"""
    cursor = conn.cursor()
    try:
        cursor.execute('''
            SELECT id, received_at
            FROM retained_normal_mail_messages
            WHERE COALESCE(received_at_sort, 0) = 0
              AND COALESCE(received_at, '') <> ''
        ''')
    except sqlite3.OperationalError:
        return 0

    updates = []
    for row_id, received_at in cursor.fetchall():
        parsed = parse_mail_datetime(received_at)
        if not parsed:
            continue
        updates.append((parsed.timestamp(), row_id))

    if not updates:
        return 0

    cursor.executemany(
        'UPDATE retained_normal_mail_messages SET received_at_sort = ? WHERE id = ?',
        updates
    )
    return len(updates)

def migrate_sensitive_data(conn):
    """迁移现有明文敏感数据为加密数据"""
    cursor = conn.cursor()

    for setting_key in ('external_api_key', 'cloudflare_admin_password'):
        row = cursor.execute(
            'SELECT value FROM settings WHERE key = ?',
            (setting_key,),
        ).fetchone()
        if row and row[0] and not is_encrypted(row[0]):
            cursor.execute(
                'UPDATE settings SET value = ? WHERE key = ?',
                (encrypt_data(row[0]), setting_key),
            )

    # 加密 groups 中的代理 URL（可能包含代理鉴权密码）
    cursor.execute('SELECT id, proxy_url, fallback_proxy_url_1, fallback_proxy_url_2 FROM groups')
    for group_id, g_proxy, g_fb1, g_fb2 in cursor.fetchall():
        g_needs = False
        ng_proxy, ng_fb1, ng_fb2 = g_proxy, g_fb1, g_fb2
        if g_proxy and not is_encrypted(g_proxy):
            ng_proxy = encrypt_data(g_proxy)
            g_needs = True
        if g_fb1 and not is_encrypted(g_fb1):
            ng_fb1 = encrypt_data(g_fb1)
            g_needs = True
        if g_fb2 and not is_encrypted(g_fb2):
            ng_fb2 = encrypt_data(g_fb2)
            g_needs = True
        if g_needs:
            cursor.execute(
                '''
                UPDATE groups
                SET proxy_url = ?, fallback_proxy_url_1 = ?, fallback_proxy_url_2 = ?
                WHERE id = ?
                ''',
                (ng_proxy, ng_fb1, ng_fb2, group_id),
            )

    # 获取所有账号
    cursor.execute(
        'SELECT id, password, refresh_token, imap_password, proxy_url, fallback_proxy_url_1, fallback_proxy_url_2 FROM accounts'
    )
    accounts = cursor.fetchall()

    migrated_count = 0
    for account_id, password, refresh_token, imap_password, proxy_url, fb1, fb2 in accounts:
        needs_update = False
        new_password = password
        new_refresh_token = refresh_token
        new_imap_password = imap_password
        new_proxy_url = proxy_url
        new_fb1 = fb1
        new_fb2 = fb2

        if password and not is_encrypted(password):
            new_password = encrypt_data(password)
            needs_update = True
        if refresh_token and not is_encrypted(refresh_token):
            new_refresh_token = encrypt_data(refresh_token)
            needs_update = True
        if imap_password and not is_encrypted(imap_password):
            new_imap_password = encrypt_data(imap_password)
            needs_update = True
        if proxy_url and not is_encrypted(proxy_url):
            new_proxy_url = encrypt_data(proxy_url)
            needs_update = True
        if fb1 and not is_encrypted(fb1):
            new_fb1 = encrypt_data(fb1)
            needs_update = True
        if fb2 and not is_encrypted(fb2):
            new_fb2 = encrypt_data(fb2)
            needs_update = True

        if needs_update:
            cursor.execute('''
                UPDATE accounts
                SET password = ?, refresh_token = ?, imap_password = ?,
                    proxy_url = ?, fallback_proxy_url_1 = ?, fallback_proxy_url_2 = ?
                WHERE id = ?
            ''', (new_password, new_refresh_token, new_imap_password, new_proxy_url, new_fb1, new_fb2, account_id))
            migrated_count += 1

    if migrated_count > 0:
        print(f"已迁移 {migrated_count} 个账号的敏感数据为加密存储")


# ==================== 应用初始化 ====================

def init_app():
    """初始化应用（确保目录和数据库存在）"""
    # 确保数据目录存在
    data_dir = os.path.dirname(DATABASE)
    if data_dir:
        os.makedirs(data_dir, exist_ok=True)
    
    # 初始化数据库
    init_db()
    
    print("=" * 60)
    print("Email Management Web 应用已初始化")
    print(f"数据库文件: {DATABASE}")
    print(f"运行目录: {runtime_root()}")
    print(f"Cloudflare Temp Email Worker: {CLOUDFLARE_WORKER_DOMAIN or '未配置'}")
    print("=" * 60)


# 在模块加载时初始化应用
init_app()


# ==================== 设置操作 ====================

def get_setting(key: str, default: str = '') -> str:
    """获取设置值"""
    db = get_db()
    cursor = db.execute('SELECT value FROM settings WHERE key = ?', (key,))
    row = cursor.fetchone()
    return row['value'] if row else default


def set_setting(key: str, value: str) -> bool:
    """设置值"""
    db = get_db()
    try:
        db.execute('''
            INSERT OR REPLACE INTO settings (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        ''', (key, value))
        db.commit()
        if key == 'normal_mail_local_retention_enabled':
            cache_updater = globals().get('set_normal_mail_local_retention_enabled_cache')
            if callable(cache_updater):
                cache_updater(value)
        return True
    except Exception:
        return False


def set_setting_encrypted(key: str, value: str) -> bool:
    normalized = value.strip() if isinstance(value, str) else value
    if normalized:
        normalized = encrypt_data(normalized)
    else:
        normalized = ''
    return set_setting(key, normalized)


def get_setting_decrypted(key: str, default: str = '') -> str:
    value = get_setting(key, default)
    if not value:
        return value
    try:
        return decrypt_data(value)
    except Exception:
        app.logger.warning('Setting %s could not be decrypted; returning empty value', key)
        return ''


def is_valid_app_timezone_name(value: str) -> bool:
    candidate = str(value or '').strip()
    if not candidate:
        return False
    try:
        ZoneInfo(candidate)
        return True
    except Exception:
        return False


def normalize_app_timezone_name(value: str, default: str = DEFAULT_APP_TIMEZONE) -> str:
    candidate = str(value or '').strip()
    if is_valid_app_timezone_name(candidate):
        return candidate

    fallback = str(default or '').strip()
    if is_valid_app_timezone_name(fallback):
        return fallback

    return FALLBACK_APP_TIMEZONE


def get_app_timezone() -> str:
    return normalize_app_timezone_name(get_setting('app_timezone', DEFAULT_APP_TIMEZONE))


def get_app_timezone_info():
    return ZoneInfo(get_app_timezone())


def get_all_settings() -> Dict[str, str]:
    """获取所有设置"""
    db = get_db()
    cursor = db.execute('SELECT key, value FROM settings')
    rows = cursor.fetchall()
    return {row['key']: row['value'] for row in rows}


# ==================== 静态资源指纹 ====================

_static_asset_hash_cache: Dict[tuple, str] = {}


def compute_static_assets_hash(relative_paths) -> str:
    static_root = Path(app.static_folder)
    paths_tuple = tuple(str(p) for p in relative_paths)
    mtime_sig = []
    for rel in paths_tuple:
        try:
            st = (static_root / rel).stat()
            mtime_sig.append((rel, st.st_mtime_ns, st.st_size))
        except OSError:
            mtime_sig.append((rel, 0, 0))
    cache_key = tuple(mtime_sig)
    cached = _static_asset_hash_cache.get(cache_key)
    if cached:
        return cached

    digest = hashlib.sha256()
    for relative_path in paths_tuple:
        digest.update(relative_path.encode('utf-8'))
        digest.update(b'\0')
        with (static_root / relative_path).open('rb') as file_obj:
            for chunk in iter(lambda: file_obj.read(65536), b''):
                digest.update(chunk)
    result = digest.hexdigest()[:16]
    if len(_static_asset_hash_cache) > 64:
        _static_asset_hash_cache.clear()
    _static_asset_hash_cache[cache_key] = result
    return result


def get_frontend_asset_hash() -> str:
    return compute_static_assets_hash(INDEX_CSS_FILES + INDEX_JS_FILES)


def get_login_password() -> str:
    """获取登录密码（优先从数据库读取）"""
    password = get_setting('login_password')
    return password if password else LOGIN_PASSWORD


def verify_login_password(password: str) -> bool:
    """校验当前登录密码。"""
    stored_password = get_login_password()
    if is_password_hashed(stored_password):
        return verify_password(password or '', stored_password)
    return secrets.compare_digest(str(password or ''), str(stored_password or ''))


LOGIN_SESSION_VERSION_SETTING_KEY = 'login_session_version'
DEFAULT_LOGIN_SESSION_VERSION = '0'
LOGIN_SESSION_DURATION_OPTIONS = (7, 30, 90, 180)
LOGIN_SESSION_PERMANENT_OPTION = 'permanent'
DEFAULT_LOGIN_SESSION_DURATION_DAYS = 30
LOGIN_SESSION_EXPIRATION_KEY = 'login_expires_at'


class WebLoginSessionInterface(SecureCookieSessionInterface):
    """为永久登录会话生成不会因应用默认期限提前失效的 Cookie。"""

    def get_expiration_time(self, app, session):
        if session.get(LOGIN_SESSION_EXPIRATION_KEY) == LOGIN_SESSION_PERMANENT_OPTION:
            return datetime.max.replace(tzinfo=timezone.utc)
        return super().get_expiration_time(app, session)


app.session_interface = WebLoginSessionInterface()


def get_login_session_now() -> float:
    """获取登录 Session 使用的当前时间，便于统一校验和测试。"""
    return time.time()


def get_login_session_version() -> str:
    """获取当前登录会话版本；修改登录密码后会轮换，用于使旧会话失效。"""
    value = str(
        get_setting(LOGIN_SESSION_VERSION_SETTING_KEY, DEFAULT_LOGIN_SESSION_VERSION)
        or DEFAULT_LOGIN_SESSION_VERSION
    ).strip()
    return value or DEFAULT_LOGIN_SESSION_VERSION


def rotate_login_session_version() -> str:
    """轮换登录会话版本，使所有旧 Web Session 失效。"""
    new_version = secrets.token_urlsafe(24)
    set_setting(LOGIN_SESSION_VERSION_SETTING_KEY, new_version)
    return new_version


def bind_login_session_version(version: Optional[str] = None) -> None:
    """把当前 session 绑定到指定（或最新）登录会话版本。"""
    session['login_session_version'] = (
        str(version) if version is not None else get_login_session_version()
    )
    session.modified = True


def normalize_login_session_duration(
    value: Any,
    allow_default: bool = False,
) -> Optional[Union[int, str]]:
    """规范化登录有效期，只允许固定选项或永久有效。"""
    if value is None:
        return DEFAULT_LOGIN_SESSION_DURATION_DAYS if allow_default else None
    if isinstance(value, str) and value.strip().lower() == LOGIN_SESSION_PERMANENT_OPTION:
        return LOGIN_SESSION_PERMANENT_OPTION
    if isinstance(value, bool) or isinstance(value, float):
        return None

    try:
        duration_days = int(value)
    except (TypeError, ValueError):
        return None

    if duration_days not in LOGIN_SESSION_DURATION_OPTIONS:
        return None
    return duration_days


def establish_web_login_session(duration_days: Optional[Union[int, str]] = None) -> None:
    """建立已登录 Web Session，并绑定固定或永久的登录期限。"""
    normalized_duration = normalize_login_session_duration(
        duration_days,
        allow_default=duration_days is None,
    )
    if normalized_duration is None:
        raise ValueError('登录有效期无效')

    session.clear()
    session['logged_in'] = True
    session.permanent = True
    if normalized_duration == LOGIN_SESSION_PERMANENT_OPTION:
        session[LOGIN_SESSION_EXPIRATION_KEY] = LOGIN_SESSION_PERMANENT_OPTION
    else:
        session[LOGIN_SESSION_EXPIRATION_KEY] = (
            get_login_session_now() + normalized_duration * 24 * 60 * 60
        )
    bind_login_session_version()


def clear_web_login_session() -> None:
    """清除 Web 登录状态。"""
    session.pop('logged_in', None)
    session.pop('login_session_version', None)
    session.pop(LOGIN_SESSION_EXPIRATION_KEY, None)
    session.modified = True


def is_web_login_session_valid() -> bool:
    """校验当前 Web Session 是否仍有效（含版本轮换和绝对过期时间）。"""
    if not session.get('logged_in'):
        return False
    expected = get_login_session_version()
    actual = session.get('login_session_version')
    # 升级前未写入 version 的旧会话：仅在尚未发生密码轮换时保留
    if actual is None:
        if expected != DEFAULT_LOGIN_SESSION_VERSION:
            return False
    elif str(actual) != expected:
        return False

    expires_at = session.get(LOGIN_SESSION_EXPIRATION_KEY)
    if expires_at == LOGIN_SESSION_PERMANENT_OPTION:
        return True
    if expires_at is None:
        # 兼容升级前已存在的 Session：从首次通过新校验时开始计默认 30 天。
        session[LOGIN_SESSION_EXPIRATION_KEY] = (
            get_login_session_now() + DEFAULT_LOGIN_SESSION_DURATION_DAYS * 24 * 60 * 60
        )
        session.modified = True
        return True

    try:
        return get_login_session_now() < float(expires_at)
    except (TypeError, ValueError):
        return False


def get_external_api_key() -> str:
    """Decrypt the API key; legacy plaintext remains readable during migration."""
    raw_value = get_setting('external_api_key', '')
    if not raw_value:
        return ''
    try:
        return decrypt_data(raw_value)
    except Exception:
        logging.getLogger(__name__).warning(
            'External API key could not be decrypted; disabling external API access'
        )
        return ''


def get_cloudflare_worker_domain() -> str:
    """获取 Cloudflare Temp Email Worker 域名"""
    domain = get_setting('cloudflare_worker_domain')
    return domain.strip() if domain else CLOUDFLARE_WORKER_DOMAIN.strip()


def get_cloudflare_email_domains() -> List[str]:
    """获取 Cloudflare Temp Email 可用域名列表"""
    raw_domains = get_setting('cloudflare_email_domains')
    value = raw_domains if raw_domains is not None else CLOUDFLARE_EMAIL_DOMAINS
    return [domain.strip() for domain in value.split(',') if domain.strip()]
