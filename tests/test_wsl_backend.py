"""Windows ↔ WSL2 后端探测、配置持久化与命令构造单元测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from autodeme.diagnostics import open_logs_directory
from autodeme.wsl import (
    DesktopBackendConfig,
    WslBackendProcess,
    build_wsl_launch_command,
    decode_wsl_output,
    detect_wsl_distros,
    is_running_in_wsl,
    load_backend_config,
    save_backend_config,
)


def test_decode_wsl_output_utf16le_and_utf8() -> None:
    utf16_bytes = "\ufeffUbuntu-22.04\r\nDebian\r\n".encode("utf-16-le")
    assert decode_wsl_output(utf16_bytes).splitlines() == ["Ubuntu-22.04", "Debian"]
    assert decode_wsl_output(b"Ubuntu\n").strip() == "Ubuntu"
    assert decode_wsl_output(b"") == ""


def test_detect_wsl_distros_on_windows(monkeypatch) -> None:
    monkeypatch.setattr("autodeme.wsl.sys.platform", "win32")
    fake = subprocess.CompletedProcess(
        args=["wsl.exe", "--list", "--quiet"],
        returncode=0,
        stdout="docker-desktop\r\ndocker-desktop-data\r\nUbuntu-24.04\r\n\r\nDebian\r\n".encode(
            "utf-16-le"
        ),
        stderr=b"",
    )
    monkeypatch.setattr("autodeme.wsl.subprocess.run", lambda *a, **k: fake)
    assert detect_wsl_distros() == ["Ubuntu-24.04", "Debian"]

    monkeypatch.setattr("autodeme.wsl.sys.platform", "darwin")
    assert detect_wsl_distros() == []


def test_backend_config_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "desktop_backend.json"
    assert load_backend_config(cfg_path) == DesktopBackendConfig()

    saved_cfg = DesktopBackendConfig(
        mode="wsl",
        distro="Ubuntu-22.04",
        python_bin="/opt/autodeme/.venv/bin/python",
    )
    save_backend_config(saved_cfg, cfg_path)
    assert load_backend_config(cfg_path) == saved_cfg

    # 非法 mode 自动回退 native
    cfg_path.write_text('{"mode": "invalid", "distro": "Ubuntu"}', encoding="utf-8")
    assert load_backend_config(cfg_path).mode == "native"


def test_build_wsl_launch_command_enforces_loopback() -> None:
    cmd = build_wsl_launch_command("Ubuntu-22.04", 18765)
    assert cmd[:4] == ["wsl.exe", "-d", "Ubuntu-22.04", "--"]
    assert "bash" in cmd and "-lc" in cmd
    inner = cmd[-1]
    assert "--host 127.0.0.1" in inner
    assert "--port 18765" in inner
    assert "--no-show" in inner
    assert "0.0.0.0" not in inner

    cmd_py = build_wsl_launch_command("Debian", 19000, python_bin="/opt/venv/bin/python")
    assert "/opt/venv/bin/python -m autodeme.cli ui --host 127.0.0.1 --port 19000" in cmd_py[-1]

    with pytest.raises(ValueError, match="无效端口"):
        build_wsl_launch_command("Ubuntu", 0)


def test_is_running_in_wsl_and_open_logs_explorer(tmp_path: Path, monkeypatch) -> None:
    proc_ver = tmp_path / "version"
    proc_ver.write_text("Linux version 5.15.153.1-microsoft-standard-WSL2", encoding="utf-8")
    monkeypatch.setattr("autodeme.wsl.sys.platform", "linux")
    assert is_running_in_wsl(proc_version_path=proc_ver) is True

    proc_ver.write_text("Linux version 6.8.0-generic", encoding="utf-8")
    assert is_running_in_wsl(proc_version_path=proc_ver) is False

    # 模拟在 WSL 内打开日志目录 -> 调起 Windows explorer.exe
    monkeypatch.setattr("autodeme.diagnostics.sys.platform", "linux")
    monkeypatch.setattr("autodeme.wsl.is_running_in_wsl", lambda: True)
    monkeypatch.setattr("autodeme.wsl.wsl_to_windows_path", lambda p: r"\\wsl$\Ubuntu\logs")
    popen_mock = MagicMock()
    monkeypatch.setattr("autodeme.diagnostics.subprocess.Popen", popen_mock)
    open_logs_directory(tmp_path / "logs")
    popen_mock.assert_called_once_with(["explorer.exe", r"\\wsl$\Ubuntu\logs"])


def test_wsl_backend_process_lifecycle(tmp_path: Path, monkeypatch) -> None:
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    popen_mock = MagicMock(return_value=fake_proc)
    monkeypatch.setattr("autodeme.wsl.subprocess.Popen", popen_mock)
    monkeypatch.setattr("autodeme.wsl.wait_for_loopback_ready", lambda port, timeout: True)

    backend = WslBackendProcess(
        distro="Ubuntu",
        port=18765,
        log_file=tmp_path / "logs" / "wsl_backend.log",
    )
    assert backend.start(timeout=5.0) is True
    assert backend.url == "http://127.0.0.1:18765"
    backend.stop()
    fake_proc.terminate.assert_called_once()


def test_windows_to_wsl_path_and_probe_parsing() -> None:
    from autodeme.wsl import parse_wsl_probe_output, windows_to_wsl_path

    assert windows_to_wsl_path(r"C:\Users\dev\autodeme-wsl-bundle.tar.gz") == (
        "/mnt/c/Users/dev/autodeme-wsl-bundle.tar.gz"
    )
    assert windows_to_wsl_path(r"D:\bundles\linux.tar.gz") == "/mnt/d/bundles/linux.tar.gz"
    assert windows_to_wsl_path("/home/dev/bundle.tar.gz") == "/home/dev/bundle.tar.gz"

    ready = parse_wsl_probe_output(
        "Ubuntu-22.04",
        "PY_VER=3.12.3\nPY_OK=1\nHAS_VENV=1\nHAS_GIT=1\nAUTODEME_PATH=/home/u/.local/share/autodeme-wsl/.venv/bin/autodeme\n",
    )
    assert ready.ready is True
    assert ready.python_version == "3.12.3"
    assert ready.error == ""

    missing_venv = parse_wsl_probe_output(
        "Ubuntu-22.04",
        "PY_VER=3.12.3\nPY_OK=1\nHAS_VENV=0\nHAS_GIT=1\nAUTODEME_PATH=\n",
    )
    assert missing_venv.ready is False
    assert "python3-venv" in missing_venv.error

    no_py = parse_wsl_probe_output("Debian", "PY_VER=3.9.2\nPY_OK=0\nHAS_VENV=0\nHAS_GIT=0\n")
    assert no_py.ready is False
    assert "Python 3.10+" in no_py.error


def test_build_wsl_setup_script_online_and_offline_no_sudo(tmp_path: Path, monkeypatch) -> None:
    from autodeme.wsl import build_wsl_setup_script, setup_wsl_backend

    online = build_wsl_setup_script(mode="online")
    assert "sudo" not in online
    assert "[STEP 1/4]" in online and "[STEP 4/4]" in online
    assert "python3.13" in online
    assert ".local/share/autodeme-wsl/.venv" in online
    assert "/mnt/*" in online

    offline = build_wsl_setup_script(
        mode="offline",
        bundle_win_path=r"C:\Temp\autodeme-wsl-bundle-linux-x64.tar.gz",
    )
    assert "sudo" not in offline
    assert "[STEP 1/3]" in offline and "[STEP 3/3]" in offline
    assert "/mnt/c/Temp/autodeme-wsl-bundle-linux-x64.tar.gz" in offline
    assert "$HOME/.local/share/autodeme-wsl/runtime/bin/autodeme" in offline
    assert "pip install" not in offline

    fake = subprocess.CompletedProcess(
        args=["wsl.exe"],
        returncode=0,
        stdout="[DONE] WSL2 运行时初始化完成\n".encode(),
        stderr=b"",
    )
    monkeypatch.setattr("autodeme.wsl.subprocess.run", lambda *a, **k: fake)
    log_file = tmp_path / "wsl_setup.log"
    ok, out = setup_wsl_backend("Ubuntu-22.04", mode="online", log_file=log_file)
    assert ok is True
    assert "[DONE]" in out
    assert log_file.exists()


def test_apply_gh_proxy() -> None:
    from autodeme.wsl import apply_gh_proxy

    url = "https://github.com/org/autodeme/releases/download/v0.1.0/autodeme-0.1.0-Setup-x64.exe"
    assert apply_gh_proxy(url, "") == url
    assert apply_gh_proxy(url, "https://ghfast.top/") == f"https://ghfast.top/{url}"
    assert apply_gh_proxy(f"https://ghfast.top/{url}", "https://ghfast.top") == (
        f"https://ghfast.top/{url}"
    )
    assert apply_gh_proxy("https://example.com/file.exe", "https://ghfast.top") == (
        "https://example.com/file.exe"
    )


def test_wsl_find_python_snippet_in_real_bash(tmp_path: Path) -> None:
    from autodeme.wsl import _WSL_FIND_PYTHON_SNIPPET, parse_wsl_probe_output

    # 用真实 bash -s 跑探测脚本，验证零语法/转义错误并能选中 python3.13
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_py = fake_bin / "python3.13"
    fake_py.write_text(
        "#!/bin/sh\n"
        'if echo "$*" | grep -q "version_info >="; then exit 0; fi\n'
        'if echo "$*" | grep -q "join(map"; then echo "3.13.2"; exit 0; fi\n'
        'if echo "$*" | grep -q "import venv"; then echo "1"; exit 0; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    script = (
        f'export PATH="{fake_bin}:$PATH"\n'
        + _WSL_FIND_PYTHON_SNIPPET
        + '\necho "PY_PATH=$PY"\necho "PY_VER=$PY_VER"\necho "PY_OK=$PY_OK"\n'
        + 'echo "HAS_VENV=$HAS_VENV"\n'
    )
    proc = subprocess.run(
        ["bash", "-s"],
        input=script.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    status = parse_wsl_probe_output("Ubuntu", proc.stdout.decode("utf-8"))
    assert status.python_ok is True
    assert status.python_version == "3.13.2"
    assert status.python_path == str(fake_py)
    assert status.has_venv_module is True
