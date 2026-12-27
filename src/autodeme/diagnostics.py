"""应用级轮转日志、7 天保留清理、敏感信息脱敏、崩溃捕获与诊断包导出（零新增依赖）。"""

from __future__ import annotations

import faulthandler
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
import time
import zipfile
from datetime import UTC, datetime
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Any

from autodeme.paths import default_logs_dir

DEFAULT_RETENTION_DAYS = 7
DEFAULT_MAX_LOG_DIR_BYTES = 500 * 1024 * 1024  # 500 MB 安全兜底上限
DIAGNOSTICS_SETTING_KEY = "diagnostics_debug"

_ROOT_LOGGER_NAME = "autodeme"
_HANDLER_MARKER = "_autodeme_diag_handler"
_EXCLUDED_NAMES = frozenset({"vault.enc", "vault.key", ".env", "credentials.json"})

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]{8,}"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)(api[_-]?key|token|secret|password|passwd|auth[_-]?token)"
            r'(\s*[:=]\s*["\']?)([^"\'\s,;}{]{6,})'
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b"), "[REDACTED]"),
)


def redact_log_text(text: str) -> str:
    """对日志文本中的常见密钥 / Token / 密码片段执行脱敏。"""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


class SecretRedactionFilter(logging.Filter):
    """在写入磁盘前对 logging.LogRecord 执行脱敏。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_log_text(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True


def _resolve_logs_dir(logs_dir: Path | None) -> Path:
    target = Path(logs_dir) if logs_dir is not None else default_logs_dir()
    target.mkdir(parents=True, exist_ok=True)
    return target


def prune_old_logs(
    logs_dir: Path,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_total_bytes: int = DEFAULT_MAX_LOG_DIR_BYTES,
    now_ts: float | None = None,
) -> list[Path]:
    """清理超过 retention_days 天的旧日志，并在超出 max_total_bytes 时按时间兜底清理。"""
    if not logs_dir.is_dir():
        return []
    now = now_ts if now_ts is not None else time.time()
    cutoff = now - max(retention_days, 1) * 86400
    removed: list[Path] = []

    candidates: list[tuple[float, int, Path]] = []
    for path in logs_dir.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() == ".zip":
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        is_active = path.name == "app.log"
        if not is_active and stat.st_mtime < cutoff:
            try:
                path.unlink()
                removed.append(path)
                continue
            except OSError:
                pass
        candidates.append((stat.st_mtime, stat.st_size, path))

    total_bytes = sum(size for _, size, _ in candidates)
    if total_bytes > max_total_bytes:
        # 仅按时间从旧到新清理非当前活跃 app.log
        candidates.sort(key=lambda item: item[0])
        for _mtime, size, path in candidates:
            if total_bytes <= max_total_bytes:
                break
            if path.name == "app.log":
                continue
            try:
                path.unlink()
                removed.append(path)
                total_bytes -= size
            except OSError:
                pass

    return removed


def _install_crash_hooks(logs_dir: Path) -> None:
    crash_log = logs_dir / "crash.log"
    try:
        crash_fh = open(crash_log, "a", encoding="utf-8")  # noqa: SIM115
        faulthandler.enable(file=crash_fh, all_threads=True)
    except Exception:
        pass

    prev_sys_hook = sys.excepthook

    def _sys_hook(exc_type: type[BaseException], exc_value: BaseException, tb: Any) -> None:
        logger = logging.getLogger(_ROOT_LOGGER_NAME)
        logger.critical("未捕获主线程异常", exc_info=(exc_type, exc_value, tb))
        try:
            prev_sys_hook(exc_type, exc_value, tb)
        except Exception:
            pass

    sys.excepthook = _sys_hook

    if hasattr(threading, "excepthook"):
        prev_thread_hook = threading.excepthook

        def _thread_hook(args: threading.ExceptHookArgs) -> None:
            logger = logging.getLogger(_ROOT_LOGGER_NAME)
            logger.critical(
                "未捕获子线程异常 (%s)",
                getattr(args.thread, "name", "unknown"),
                exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
            )
            try:
                prev_thread_hook(args)
            except Exception:
                pass

        threading.excepthook = _thread_hook


def resolve_initial_log_level(*, persisted_debug: bool = False) -> int:
    """优先级：环境变量 AUTODEME_LOG_LEVEL > 持久化设置 > INFO。"""
    env_level = os.environ.get("AUTODEME_LOG_LEVEL", "").strip().upper()
    if env_level == "DEBUG":
        return logging.DEBUG
    if env_level in {"INFO", "WARNING", "ERROR", "CRITICAL"}:
        return getattr(logging, env_level)
    return logging.DEBUG if persisted_debug else logging.INFO


def configure_logging(
    logs_dir: Path | None = None,
    *,
    level: int | str = logging.INFO,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    max_total_bytes: int = DEFAULT_MAX_LOG_DIR_BYTES,
    enable_crash_hooks: bool = True,
) -> Path:
    """初始化应用级按天轮转日志（保留最近 7 天，带脱敏过滤与崩溃钩子）。"""
    resolved_dir = _resolve_logs_dir(logs_dir)
    prune_old_logs(
        resolved_dir,
        retention_days=retention_days,
        max_total_bytes=max_total_bytes,
    )

    numeric_level = (
        getattr(logging, level.upper(), logging.INFO) if isinstance(level, str) else int(level)
    )
    logger = logging.getLogger(_ROOT_LOGGER_NAME)
    logger.setLevel(numeric_level)

    # 移除旧的同标记 handler，保证重复调用幂等
    for h in list(logger.handlers):
        if getattr(h, _HANDLER_MARKER, False):
            logger.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

    log_file = resolved_dir / "app.log"
    handler = TimedRotatingFileHandler(
        filename=str(log_file),
        when="midnight",
        interval=1,
        backupCount=max(retention_days, 1),
        encoding="utf-8",
        delay=False,
    )
    handler.setLevel(numeric_level)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s [%(levelname)s] %(name)s (%(threadName)s): %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    handler.addFilter(SecretRedactionFilter())
    setattr(handler, _HANDLER_MARKER, True)
    logger.addHandler(handler)

    if enable_crash_hooks:
        _install_crash_hooks(resolved_dir)

    logger.info(
        "autodeme 日志已初始化: dir=%s level=%s retention_days=%d",
        resolved_dir,
        logging.getLevelName(numeric_level),
        retention_days,
    )
    return log_file


def set_runtime_log_level(*, debug: bool) -> int:
    """运行期热切换诊断日志级别（无需重启应用）。"""
    new_level = logging.DEBUG if debug else logging.INFO
    logger = logging.getLogger(_ROOT_LOGGER_NAME)
    logger.setLevel(new_level)
    for h in logger.handlers:
        if getattr(h, _HANDLER_MARKER, False):
            h.setLevel(new_level)
    logger.info("诊断日志级别已切换为: %s", logging.getLevelName(new_level))
    return new_level


def _collect_system_info(extra_info: dict[str, Any] | None = None) -> dict[str, Any]:
    info: dict[str, Any] = {
        "exported_at": datetime.now(UTC).isoformat(),
        "platform": platform.platform(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": sys.version,
        "log_level": logging.getLevelName(logging.getLogger(_ROOT_LOGGER_NAME).level),
    }
    try:
        import importlib.metadata

        info["autodeme_version"] = importlib.metadata.version("autodeme")
    except Exception:
        info["autodeme_version"] = "unknown"
    try:
        import importlib.metadata

        info["codebuddy_agent_sdk_version"] = importlib.metadata.version("codebuddy-agent-sdk")
    except Exception:
        info["codebuddy_agent_sdk_version"] = "unknown"
    if extra_info:
        info.update(extra_info)
    return info


def export_diagnostics_zip(
    *,
    logs_dir: Path | None = None,
    output_dir: Path | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    extra_info: dict[str, Any] | None = None,
) -> Path:
    """打包导出最近 N 天的应用日志、崩溃日志、脱敏 debug.jsonl 与系统摘要。"""
    src_dir = _resolve_logs_dir(logs_dir)
    out_dir = _resolve_logs_dir(output_dir or src_dir)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    zip_path = out_dir / f"autodeme-diag-{ts}.zip"
    cutoff = time.time() - max(retention_days, 1) * 86400

    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        sys_info = _collect_system_info(extra_info)
        zf.writestr(
            "system_info.json",
            redact_log_text(json.dumps(sys_info, ensure_ascii=False, indent=2)),
        )
        for path in sorted(src_dir.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() == ".zip":
                continue
            if path.name.lower() in _EXCLUDED_NAMES:
                continue
            rel = path.relative_to(src_dir).as_posix()
            # 只打包应用日志、崩溃日志与会话 debug.jsonl，避免混入无关文件
            is_app_log = path.name == "app.log" or path.name.startswith("app.log.")
            is_crash = path.name == "crash.log"
            is_debug_jsonl = path.name == "debug.jsonl"
            if not (is_app_log or is_crash or is_debug_jsonl):
                continue
            try:
                if path.name != "app.log" and path.stat().st_mtime < cutoff:
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            zf.writestr(rel, redact_log_text(content))

    return zip_path


def open_logs_directory(logs_dir: Path | None = None) -> Path:
    """使用系统文件管理器打开日志目录（WSL 内自动调用 Windows explorer.exe）。"""
    from autodeme.wsl import is_running_in_wsl, wsl_to_windows_path

    target = _resolve_logs_dir(logs_dir)
    if sys.platform.startswith("win"):
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif is_running_in_wsl():
        win_path = wsl_to_windows_path(target)
        subprocess.Popen(["explorer.exe", win_path])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])
    return target
