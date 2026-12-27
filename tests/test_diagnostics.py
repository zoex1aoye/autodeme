"""应用级 7 天轮转日志、脱敏过滤器与诊断包导出单元测试。"""

from __future__ import annotations

import json
import logging
import os
import time
import zipfile
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from autodeme.compiler.compiler import NodeCompiler
from autodeme.diagnostics import (
    configure_logging,
    export_diagnostics_zip,
    prune_old_logs,
    redact_log_text,
    resolve_initial_log_level,
    set_runtime_log_level,
)
from autodeme.ledger.store import LedgerStore
from autodeme.ui.app import create_demo_runner
from autodeme.workflow.machine import OrchestratorService


def test_redact_log_text_masks_secrets() -> None:
    raw = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456\n"
        "api_key=sk-1234567890abcdef1234\n"
        'password="super_secret_password"\n'
        "normal_line=hello"
    )
    redacted = redact_log_text(raw)
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "sk-1234567890abcdef1234" not in redacted
    assert "super_secret_password" not in redacted
    assert "[REDACTED]" in redacted
    assert "normal_line=hello" in redacted


def test_prune_old_logs_enforces_7_day_retention_and_size_cap(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    now = time.time()

    active = logs_dir / "app.log"
    active.write_text("active", encoding="utf-8")
    os.utime(active, (now - 10 * 86400, now - 10 * 86400))  # 活跃文件即使陈旧也不删除

    recent = logs_dir / "app.log.2026-12-25"
    recent.write_text("recent" * 50, encoding="utf-8")
    os.utime(recent, (now - 2 * 86400, now - 2 * 86400))

    expired = logs_dir / "app.log.2026-12-10"
    expired.write_text("expired", encoding="utf-8")
    os.utime(expired, (now - 9 * 86400, now - 9 * 86400))

    removed = prune_old_logs(logs_dir, retention_days=7, max_total_bytes=1024 * 1024, now_ts=now)
    assert expired in removed
    assert not expired.exists()
    assert active.exists()
    assert recent.exists()

    # 超出总量上限时按时间从旧到新清理
    older = logs_dir / "app.log.2026-12-24"
    older.write_bytes(b"x" * 200)
    os.utime(older, (now - 3 * 86400, now - 3 * 86400))
    removed_cap = prune_old_logs(logs_dir, retention_days=7, max_total_bytes=350, now_ts=now)
    assert older in removed_cap
    assert active.exists()


def test_configure_logging_daily_7_days_and_hot_toggle(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    log_file = configure_logging(
        logs_dir=logs_dir,
        level="INFO",
        retention_days=7,
        enable_crash_hooks=False,
    )
    assert log_file == logs_dir / "app.log"
    logger = logging.getLogger("autodeme")
    timed_handlers = [h for h in logger.handlers if isinstance(h, TimedRotatingFileHandler)]
    assert timed_handlers
    h = timed_handlers[-1]
    assert h.backupCount == 7
    assert h.when == "MIDNIGHT"

    logger.debug("should-not-appear-at-info")
    logger.info("hello api_key=sk-abcdef1234567890")
    set_runtime_log_level(debug=True)
    logger.debug("should-appear-at-debug")
    h.flush()

    content = log_file.read_text(encoding="utf-8")
    assert "should-not-appear-at-info" not in content
    assert "should-appear-at-debug" in content
    assert "sk-abcdef1234567890" not in content
    assert "[REDACTED]" in content

    # 恢复默认级别避免影响后续测试
    set_runtime_log_level(debug=False)


def test_resolve_initial_log_level_precedence(monkeypatch) -> None:
    monkeypatch.delenv("AUTODEME_LOG_LEVEL", raising=False)
    assert resolve_initial_log_level(persisted_debug=False) == logging.INFO
    assert resolve_initial_log_level(persisted_debug=True) == logging.DEBUG
    monkeypatch.setenv("AUTODEME_LOG_LEVEL", "DEBUG")
    assert resolve_initial_log_level(persisted_debug=False) == logging.DEBUG
    monkeypatch.setenv("AUTODEME_LOG_LEVEL", "WARNING")
    assert resolve_initial_log_level(persisted_debug=True) == logging.WARNING


def test_export_diagnostics_zip_redacts_and_excludes_secrets(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    task_log_dir = logs_dir / "sess-1"
    task_log_dir.mkdir(parents=True)

    (logs_dir / "app.log").write_text("info token=sk-secret999999999999\n", encoding="utf-8")
    (logs_dir / "crash.log").write_text("Traceback demo\n", encoding="utf-8")
    (task_log_dir / "debug.jsonl").write_text(
        '{"event":"test","msg":"ok"}\n',
        encoding="utf-8",
    )
    # 绝不能被打包进去的敏感/无关文件
    (logs_dir / "vault.enc").write_bytes(b"SECRET_VAULT")
    (logs_dir / ".env").write_text("API_KEY=real_key\n", encoding="utf-8")

    old_file = logs_dir / "app.log.2026-12-01"
    old_file.write_text("too old\n", encoding="utf-8")
    old_ts = time.time() - 10 * 86400
    os.utime(old_file, (old_ts, old_ts))

    zip_path = export_diagnostics_zip(logs_dir=logs_dir, output_dir=tmp_path, retention_days=7)
    assert zip_path.exists()
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "system_info.json" in names
        assert "app.log" in names
        assert "crash.log" in names
        assert "sess-1/debug.jsonl" in names
        assert "vault.enc" not in names
        assert ".env" not in names
        assert "app.log.2026-12-01" not in names

        app_txt = zf.read("app.log").decode("utf-8")
        assert "sk-secret999999999999" not in app_txt
        assert "[REDACTED]" in app_txt
        sys_info = json.loads(zf.read("system_info.json").decode("utf-8"))
        assert "platform" in sys_info


async def test_service_diagnostics_setting_and_export(tmp_path: Path) -> None:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=create_demo_runner(),
    )
    assert await service.get_diagnostics_debug() is False
    assert await service.set_diagnostics_debug(True) is True
    assert await service.get_diagnostics_debug() is True
    set_runtime_log_level(debug=False)

    zip_path = await service.export_diagnostics_package()
    assert zip_path.exists()
    assert zip_path.suffix == ".zip"
