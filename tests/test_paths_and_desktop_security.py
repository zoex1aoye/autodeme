"""跨平台用户数据目录与桌面客户端强本机回环安全策略单测。"""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

from autodeme.cli import _cmd_ui
from autodeme.paths import (
    default_artifacts_dir,
    default_db_path,
    default_knowledge_dir,
    default_logs_dir,
    default_vault_dir,
    get_user_data_dir,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "packaging"))
from desktop_entry import _pick_free_loopback_port  # noqa: E402


def test_user_data_dir_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\dev\AppData\Local")
    d = get_user_data_dir(platform_name="win32")
    assert str(d).endswith("autodeme")
    assert "AppData" in str(d)


def test_user_data_dir_macos() -> None:
    d = get_user_data_dir(platform_name="darwin")
    assert d == Path.home() / "Library" / "Application Support" / "autodeme"


def test_user_data_dir_linux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    d = get_user_data_dir(platform_name="linux")
    assert d == tmp_path / "xdg" / "autodeme"


def test_default_persistent_subdirs_live_under_data_dir() -> None:
    root = get_user_data_dir()
    for p in (
        default_db_path(),
        default_vault_dir(),
        default_logs_dir(),
        default_artifacts_dir(),
        default_knowledge_dir(),
    ):
        assert p.parent == root


def test_native_desktop_mode_rejects_allow_lan(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="禁止开启局域网可见"):
        _cmd_ui(
            host="0.0.0.0",
            port=8765,
            db_path=tmp_path / "ledger.sqlite3",
            native=True,
            show=False,
            demo=True,
            allow_lan=True,
        )


def test_native_desktop_mode_forces_loopback_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    def _fake_run_ui(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("autodeme.ui.app.run_ui", _fake_run_ui)
    rc = _cmd_ui(
        host="0.0.0.0",
        port=8765,
        db_path=tmp_path / "ledger.sqlite3",
        native=True,
        show=False,
        demo=True,
        allow_lan=False,
    )
    assert rc == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["allow_lan"] is False


def test_pick_free_loopback_port_returns_valid_ephemeral_port() -> None:
    port = _pick_free_loopback_port()
    assert 1024 <= port <= 65535
    # 验证端口确实可在本机 127.0.0.1 绑定
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", port))
