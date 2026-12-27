"""PyInstaller 桌面客户端启动入口（强制 127.0.0.1 本机回环、随机端口、可选 WSL2 后端）。"""

from __future__ import annotations

import logging
import os
import socket
import sys
import webbrowser

from autodeme.diagnostics import configure_logging, resolve_initial_log_level
from autodeme.e2e.loopback import NetworkExposurePolicy, validate_bind_host
from autodeme.paths import default_db_path, default_logs_dir, get_user_data_dir
from autodeme.ui.app import run_ui
from autodeme.wsl import WslBackendProcess, detect_wsl_distros, load_backend_config

logger = logging.getLogger("autodeme.desktop")


def _pick_free_loopback_port() -> int:
    """在 127.0.0.1 上向操作系统申请一个空闲随机端口（绝不监听 0.0.0.0）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _open_remote_window(url: str) -> None:
    """在桌面窗口中打开已就绪的 WSL 后端地址（优先 pywebview，回退默认浏览器）。"""
    try:
        import webview  # type: ignore[import-not-found]

        webview.create_window("autodeme", url, width=1360, height=860)
        webview.start()
    except Exception:
        logger.warning("pywebview 不可用，回退系统浏览器打开 %s", url)
        webbrowser.open(url)


def _try_run_wsl_backend(port: int) -> bool:
    cfg = load_backend_config()
    env_mode = os.environ.get("AUTODEME_BACKEND", "").strip().lower()
    mode = env_mode if env_mode in {"native", "wsl"} else cfg.mode
    if mode != "wsl" or not sys.platform.startswith("win"):
        return False

    distro = os.environ.get("AUTODEME_WSL_DISTRO", "").strip() or cfg.distro
    available = detect_wsl_distros()
    if not available:
        logger.warning("未检测到可用 WSL 发行版，自动回退至 Windows 本机原生模式")
        return False
    if not distro or distro not in available:
        distro = available[0]

    backend = WslBackendProcess(
        distro=distro,
        port=port,
        log_file=default_logs_dir() / "wsl_backend.log",
        python_bin=cfg.python_bin,
    )
    if not backend.start(timeout=30.0):
        logger.error("WSL 后端启动失败 (distro=%s)，回退至 Windows 本机原生模式", distro)
        return False
    try:
        _open_remote_window(backend.url)
    finally:
        backend.stop()
    return True


def main() -> None:
    data_dir = get_user_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    configure_logging(
        logs_dir=default_logs_dir(),
        level=resolve_initial_log_level(persisted_debug=False),
        retention_days=7,
        enable_crash_hooks=True,
    )
    safe_host = validate_bind_host("127.0.0.1", policy=NetworkExposurePolicy.LOOPBACK_ONLY)
    port = _pick_free_loopback_port()

    if _try_run_wsl_backend(port):
        return

    run_ui(
        host=safe_host,
        port=port,
        db_path=default_db_path(),
        show=False,
        native=True,
        demo=False,
        allow_lan=False,
    )


if __name__ == "__main__":
    main()
