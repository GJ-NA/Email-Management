"""Settings API, scheduler timezone/shutdown, desktop runtime, Windows PyInstaller packaging, and JS runtime utilities."""

import ast
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from email_management_web import runtime


ROOT_DIR = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Settings API, cron validation, and color/log helpers
# ---------------------------------------------------------------------------

def test_settings_api_timezone_display_concurrency_and_validation(app_mod, client):
    # Never exposes raw login_password hash.
    initial = client.get('/api/settings').get_json()['settings']
    assert 'login_password' not in initial and 'login_password_masked' in initial

    # Valid timezone, display flags, and concurrency settings persist.
    ok = client.put('/api/settings', json={
        'app_timezone': 'America/Los_Angeles',
        'show_account_created_at': False,
        'show_group_id': False,
        'refresh_concurrency': 12,
        'verify_concurrency': 10,
        'refresh_skip_recent_days': 7,
    }).get_json()
    assert ok['success'] is True

    saved = client.get('/api/settings').get_json()['settings']
    assert saved['app_timezone'] == 'America/Los_Angeles'
    assert saved['show_account_created_at'] == 'false'
    assert saved['show_group_id'] == 'false'
    assert saved['refresh_concurrency'] == '12'
    assert saved['verify_concurrency'] == '10'
    assert saved['refresh_skip_recent_days'] == '7'

    # Rejects invalid timezone & short external API key (<12 chars).
    bad_tz = client.put('/api/settings', json={'app_timezone': 'Mars/Olympus_Mons'}).get_json()
    assert bad_tz['success'] is False and 'Invalid time zone' in bad_tz['error']
    short_key = client.put('/api/settings', json={'external_api_key': 'short'}).get_json()
    assert short_key['success'] is False and '12' in short_key['error']

    # Cron validation honors requested timezone.
    cron = client.post('/api/settings/validate-cron', json={'cron_expression': '0 2 * * *', 'time_zone': 'UTC'}).get_json()
    assert cron['success'] is True and cron['valid'] is True and cron['next_run'].endswith('+00:00')

    # Safe color & log level normalization.
    assert app_mod.normalize_hex_color('#abc') == '#aabbcc'
    assert app_mod.normalize_hex_color('url(javascript:alert(1))', '#9ca3af') == '#9ca3af'
    assert app_mod.resolve_log_level('DEBUG') == 10 and app_mod.resolve_log_level('invalid') == 20


def test_bundled_index_css_route_serves_combined_stylesheet(client):
    resp = client.get('/assets/index.css')
    assert resp.status_code == 200
    css = resp.get_data(as_text=True)
    assert len(css) > 1000 and '@import' not in css


# ---------------------------------------------------------------------------
# Scheduler timezone backfill & idempotent shutdown
# ---------------------------------------------------------------------------

def test_scheduler_restores_legacy_timezone_and_idempotent_atexit_shutdown(app_mod):
    with app_mod.app.app_context():
        db = app_mod.get_db()
        db.execute("DELETE FROM settings WHERE key = 'app_timezone'")
        db.execute("UPDATE settings SET value = 'true' WHERE key = 'enable_scheduled_refresh'")
        db.execute("UPDATE settings SET value = 'false' WHERE key = 'use_cron_schedule'")
        db.commit()
        app_mod.init_db()
        assert app_mod.get_app_timezone() == app_mod.DEFAULT_APP_TIMEZONE

    registered = []

    class FakeScheduler:
        def __init__(self, timezone=None):
            self.timezone, self.jobs, self.started, self.shutdown_calls = timezone, [], False, 0

        def add_job(self, func=None, trigger=None, **kw):
            self.jobs.append({'func': func, 'trigger': trigger, **kw})

        def start(self):
            self.started = True

        def shutdown(self, wait=True):
            self.shutdown_calls += 1
            if not self.started:
                raise RuntimeError('Scheduler is not running')
            self.started = False

    with patch('apscheduler.schedulers.background.BackgroundScheduler', FakeScheduler), \
            patch('apscheduler.triggers.cron.CronTrigger', side_effect=lambda **kw: kw), \
            patch('apscheduler.triggers.interval.IntervalTrigger', side_effect=lambda **kw: kw), \
            patch('atexit.register', side_effect=registered.append), \
            patch('builtins.print'):
        sched = app_mod.init_scheduler()

    assert isinstance(sched, FakeScheduler) and sched.started is True
    assert str(sched.timezone) == app_mod.DEFAULT_APP_TIMEZONE
    assert any(j.get('id') == 'token_refresh' for j in sched.jobs)

    app_mod.shutdown_scheduler()
    registered[0]()  # Calling atexit callback after manual shutdown must be a safe no-op.
    assert sched.shutdown_calls == 1 and sched.started is False


# ---------------------------------------------------------------------------
# Runtime, desktop tray lifecycle, and Windows PyInstaller packaging
# ---------------------------------------------------------------------------

def test_runtime_secret_key_and_desktop_tray_lifecycle(app_mod, monkeypatch):
    monkeypatch.setenv('SECRET_KEY', '  abc123\n')
    assert runtime.resolve_secret_key() == 'abc123'

    runner_calls = []
    with patch.dict(os.environ, {'PORT': '51234', 'HOST': '127.0.0.1', 'FLASK_ENV': 'production'}), \
            patch.object(app_mod, 'is_frozen', return_value=True), \
            patch.object(app_mod.os, 'name', 'posix'), \
            patch.object(app_mod.sys, 'platform', 'darwin'), \
            patch.object(app_mod, 'run_desktop_app', side_effect=lambda *a: runner_calls.append(a)), \
            patch.object(app_mod, 'init_scheduler') as sched_m, \
            patch.object(app_mod.app, 'run') as run_m, \
            patch('builtins.print'):
        app_mod.main()
    assert runner_calls == [('http://127.0.0.1:51234', '127.0.0.1', 51234)]
    sched_m.assert_not_called() and run_m.assert_not_called()

    events = []

    class FakeServer:
        def __init__(self, host, port): events.append(('server', host, port))
        def start(self): events.append('start')
        def stop(self): events.append('stop')

    class FakeTimer:
        def __init__(self, delay, _cb): self.delay = delay
        def start(self): events.append(('timer', self.delay))

    class FakeTray:
        def __init__(self, tooltip, _on_open, on_exit): self.tooltip, self.on_exit = tooltip, on_exit
        def run(self):
            events.append(('tray', self.tooltip))
            self.on_exit()

    fake_tray_mod = types.ModuleType('email_management_web.windows_tray')
    fake_tray_mod.WindowsTrayApp = FakeTray
    with patch.object(app_mod, 'DesktopServer', FakeServer), \
            patch.object(app_mod.threading, 'Timer', FakeTimer), \
            patch.dict(sys.modules, {'email_management_web.windows_tray': fake_tray_mod}):
        app_mod.run_desktop_app('http://127.0.0.1:51234', '127.0.0.1', 51234)
    assert events == [('server', '127.0.0.1', 51234), 'start', ('timer', 1.0), ('tray', 'Email Management'), 'stop']


def _run_spec_dll_helper(platform, prefix, base_prefix):
    tree = ast.parse((ROOT_DIR / 'email_management.spec').read_text(encoding='utf-8'))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'configure_windows_dll_search_path')
    ns = {'os': os, 'Path': Path, 'sys': SimpleNamespace(platform=platform, prefix=str(prefix), base_prefix=str(base_prefix))}
    exec(compile(ast.Module(body=[fn], type_ignores=[]), 'email_management.spec', 'exec'), ns)
    ns['configure_windows_dll_search_path']()


@pytest.mark.skipif(sys.platform != 'win32', reason='Windows DLL resolution')
def test_windows_packaging_conda_dll_spec_script_and_tray_icon(tmp_path, monkeypatch):
    from PIL import Image
    from PyInstaller.depend.bindepend import resolve_library_path

    base = tmp_path / 'conda'
    lib = base / 'Library' / 'bin'
    lib.mkdir(parents=True)
    pe = Path(sys.executable).read_bytes()
    for name in ('sqlite3.dll', 'ffi.dll', 'libmpdec-4.dll'):
        (lib / name).write_bytes(pe)
    monkeypatch.setenv('PATH', '')
    _run_spec_dll_helper('win32', tmp_path / 'venv', base)
    for name in ('sqlite3.dll', 'ffi.dll', 'libmpdec-4.dll'):
        assert Path(resolve_library_path(name)) == lib / name

    monkeypatch.setenv('PATH', 'orig')
    _run_spec_dll_helper('darwin', tmp_path, base)
    assert os.environ['PATH'] == 'orig'

    spec = (ROOT_DIR / 'email_management.spec').read_text(encoding='utf-8')
    assert 'name="EmailManagement"' in spec and 'console=False' in spec and 'email-management-icon.ico' in spec
    script = (ROOT_DIR / 'scripts' / 'build-windows-exe.ps1').read_text(encoding='utf-8')
    assert 'email_management.spec' in script and 'EMAIL_MANAGEMENT_HOME=runtime' in script
    with Image.open(ROOT_DIR / 'assets' / 'email-management-icon.png') as icon:
        assert icon.mode == 'RGBA' and icon.getchannel('A').getextrema() == (0, 255)


# ---------------------------------------------------------------------------
# Real Node.js execution tests for JS helpers (OTP extraction & file sizes)
# ---------------------------------------------------------------------------

def test_js_otp_extraction_and_attachment_size_formatting():
    utils_js = (ROOT_DIR / 'static' / 'js' / 'index' / '06-utils-oauth.js').read_text(encoding='utf-8')
    emails_js = (ROOT_DIR / 'static' / 'js' / 'index' / '05-emails.js').read_text(encoding='utf-8')

    # Extract formatAttachmentSize cleanly.
    start = emails_js.index('function formatAttachmentSize')
    body_start = emails_js.index('{', start)
    depth = 0
    end = body_start
    for idx in range(body_start, len(emails_js)):
        if emails_js[idx] == '{':
            depth += 1
        elif emails_js[idx] == '}':
            depth -= 1
            if depth == 0:
                end = idx + 1
                break
    fmt_fn = emails_js[start:end]

    cases = [
        ['您的登录验证码', '您的验证码是 482910，5分钟内有效', '482910'],
        ['您的登录验证码', '您的验证码（10分钟内有效）：739201', '739201'],
        ['Sign-in verification', 'Your verification code is 903412 for login.', '903412'],
        ['Your temporary ChatGPT verification code', '<div><p>Enter this temporary verification code to continue:</p><div>956546</div></div>', '956546'],
        ['Your verification code', 'Use this verification code (expires in 15 minutes): 123-456', '123456'],
        ['Google Verification', 'Your one-time code is G-842109. Do not share it.', '842109'],
        ['CUN.AI邮箱验证邮件', '您的验证码为: 5689f3\n10分钟内有效', '5689f3'],
        ['SpaceXAI confirmation code: 153-528', 'Validate your email', '153528'],
        ['Verify your email to claim $ 1.000000 credit', 'Hi wtedi85dj8e, thanks for signing up.', ''],
        ['Invoice 2026', 'Thank you for your payment of $1200 in 2026.', ''],
        ['Welcome to RoboNeo', 'Hi M1291063422, Welcome to RoboNeo', ''],
    ]
    script = (
        'const document = { addEventListener() {} }; const window = {};\n'
        + utils_js + '\n' + fmt_fn + '\n'
        + f'const cases = {json.dumps(cases, ensure_ascii=False)};\n'
        + 'for (const [s, b, exp] of cases) {\n'
        + '  const got = extractVerificationCode(s, b);\n'
        + '  if (got !== exp) { console.error("OTP MISMATCH", s, exp, got); process.exit(1); }\n'
        + '}\n'
        + 'const sizes = [1024, 1536, 1572864].map(formatAttachmentSize);\n'
        + 'console.log(JSON.stringify(sizes));\n'
    )
    res = subprocess.run(['node', '-e', script], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr + res.stdout
    assert json.loads(res.stdout.strip()) == ['1 KB', '1.5 KB', '1.5 MB']
