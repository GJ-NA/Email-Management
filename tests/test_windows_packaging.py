from pathlib import Path
import ast
import os
import sys
from types import SimpleNamespace
import pytest


ROOT_DIR = Path(__file__).resolve().parents[1]


def _configure_dll_search_path(platform, prefix, base_prefix):
    tree = ast.parse((ROOT_DIR / "email_management.spec").read_text(encoding="utf-8"))
    function = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "configure_windows_dll_search_path"
    )
    namespace = {
        "os": os,
        "Path": Path,
        "sys": SimpleNamespace(platform=platform, prefix=str(prefix), base_prefix=str(base_prefix)),
    }
    exec(compile(ast.Module(body=[function], type_ignores=[]), "email_management.spec", "exec"), namespace)
    namespace["configure_windows_dll_search_path"]()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DLL resolution")
def test_conda_venv_build_resolves_native_runtime_dlls(tmp_path, monkeypatch):
    from PyInstaller.depend.bindepend import resolve_library_path

    base = tmp_path / "conda"
    library = base / "Library" / "bin"
    library.mkdir(parents=True)
    # PyInstaller accepts candidates only after validating their PE architecture.
    pe_bytes = Path(sys.executable).read_bytes()
    for name in ("sqlite3.dll", "ffi.dll", "libmpdec-4.dll"):
        (library / name).write_bytes(pe_bytes)
    monkeypatch.setenv("PATH", "")

    _configure_dll_search_path("win32", tmp_path / "venv", base)

    for name in ("sqlite3.dll", "ffi.dll", "libmpdec-4.dll"):
        assert Path(resolve_library_path(name)) == library / name
    assert os.environ["PATH"].split(os.pathsep)[0] == str(library)


def test_native_python_and_non_windows_build_keep_search_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "original-path")
    _configure_dll_search_path("win32", tmp_path, tmp_path)
    assert os.environ["PATH"] == "original-path"
    (tmp_path / "Library" / "bin").mkdir(parents=True)
    _configure_dll_search_path("darwin", tmp_path, tmp_path)
    assert os.environ["PATH"] == "original-path"


def test_windows_build_script_targets_existing_pyinstaller_spec():
    script = (ROOT_DIR / "scripts/build-windows-exe.ps1").read_text(encoding="utf-8")

    assert "PyInstaller" in script
    assert "email_management.spec" in script
    assert "--distpath" in script
    assert "Join-Path $root 'EmailManagement.exe'" in script
    assert "Join-Path $root '.env'" in script
    assert "InstallIfMissing" in script


def test_windows_spec_is_windowed_desktop_entrypoint():
    spec = (ROOT_DIR / "email_management.spec").read_text(encoding="utf-8")

    assert 'name="EmailManagement"' in spec
    assert "console=False" in spec
    assert '"email_management.py"' in spec
    assert '"assets"' in spec
    assert 'email-management-icon.ico' in spec
    darwin_branch, windows_branch = spec.split("else:", 1)
    assert 'icon=str(icon_path)' not in darwin_branch
    assert 'icon=str(icon_path)' in windows_branch


def test_runtime_supports_env_next_to_frozen_executable():
    runtime = (ROOT_DIR / "email_management_web/runtime.py").read_text(encoding="utf-8")

    assert "Path(sys.executable).resolve().parent / \".env\"" in runtime
    assert "root = root.resolve()" in runtime
    assert "EMAIL_MANAGEMENT_ENV_FILE" in runtime


def test_local_build_preserves_project_runtime_without_copying_secrets():
    script = (ROOT_DIR / "scripts/build-windows-exe.ps1").read_text(encoding="utf-8")

    assert "EMAIL_MANAGEMENT_HOME=runtime" in script
    assert "This file contains no secrets" in script
    assert "Join-Path $root '.env'" in script


def test_packaged_icon_is_transparent_and_included_for_the_tray():
    from PIL import Image

    icon_path = ROOT_DIR / "assets/email-management-icon.png"
    tray = (ROOT_DIR / "email_management_web/windows_tray.py").read_text(encoding="utf-8")

    with Image.open(icon_path) as icon:
        assert icon.mode == "RGBA"
        assert icon.getchannel("A").getextrema()[0] == 0
        assert icon.getchannel("A").getextrema()[1] == 255
    assert 'resource_path("assets", "email-management-icon.png")' in tray
