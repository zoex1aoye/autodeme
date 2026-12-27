"""进程组级安全子进程执行器与 Commit 前物理安全闸门。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

_FORBIDDEN_DIRS: frozenset[str] = frozenset({"node_modules", "dist", "build", ".next"})
_FORBIDDEN_SUFFIXES: tuple[str, ...] = (".pem", ".key")

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    (
        "generic_secret_assignment",
        re.compile(
            r"""(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token)\s*[:=]\s*["'][A-Za-z0-9_\-./+=]{16,}["']"""
        ),
    ),
    (
        "database_connection_uri",
        re.compile(
            r"""(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss)://[^\s"']+"""
        ),
    ),
    (
        "jdbc_connection_uri",
        re.compile(r"""(?i)\bjdbc:[a-z0-9]+://[^\s"']+"""),
    ),
)


class CommitSafetyReport(BaseModel):
    """Commit 前物理安全闸门检查报告。"""

    passed: bool
    summary: str
    blocked_paths: list[str] = Field(default_factory=list)
    secret_findings: list[str] = Field(default_factory=list)
    oversized_reason: str | None = None
    file_count: int = 0
    line_changes: int = 0
    scanner: str = "regex"  # gitleaks | regex | none


async def _terminate_process_group(
    proc: asyncio.subprocess.Process,
    *,
    grace_s: float = 2.0,
) -> None:
    """在 POSIX 下向整个进程组发送 SIGTERM，超时未退再升级 SIGKILL 并回收进程。"""
    if proc.returncode is not None:
        return

    if os.name == "posix":
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_s)
            return
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGKILL)
    else:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_s)
            return
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()

    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)


async def run_command_in_process_group(
    cmd: list[str],
    *,
    cwd: Path,
    timeout_s: float = 120.0,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    """在独立进程组内运行子进程；超时或被取消时回收整个进程组避免孤儿进程。"""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=(os.name == "posix"),
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except TimeoutError as exc:
        await _terminate_process_group(proc)
        raise TimeoutError(f"命令执行超时（>{timeout_s}s）: {' '.join(cmd)}") from exc
    except asyncio.CancelledError:
        await _terminate_process_group(proc)
        raise

    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


def _is_forbidden_staged_path(rel_posix: str) -> str | None:
    """判断单个相对路径是否命中敏感/产物拦截规则。"""
    norm = rel_posix.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    p = PurePosixPath(norm)
    parts = p.parts
    name = p.name
    name_lower = name.lower()

    # 1. 目录型构建产物 / 依赖
    for part in parts[:-1]:
        if part in _FORBIDDEN_DIRS:
            return f"{rel_posix} (禁止提交产物/依赖目录 {part}/)"
    if name in _FORBIDDEN_DIRS:
        return f"{rel_posix} (禁止提交产物/依赖目录 {name}/)"

    # 2. .env 系列（显式放行 .env.example）
    if name_lower == ".env" or (name_lower.startswith(".env.") and name_lower != ".env.example"):
        return f"{rel_posix} (禁止提交环境变量敏感文件)"

    # 3. 私钥、证书与认证态/抓包文件
    if name_lower.endswith(_FORBIDDEN_SUFFIXES):
        return f"{rel_posix} (禁止提交密钥/证书文件)"
    if name_lower.endswith((".har", ".cookies")) or name_lower == "cookies.txt":
        return f"{rel_posix} (禁止提交认证态或 HAR 抓包文件)"
    if "storagestate" in name_lower and name_lower.endswith(".json"):
        return f"{rel_posix} (禁止提交 Playwright storageState 认证文件)"
    if "playwright/.auth/" in rel_posix.lower() or ".autodeme/auth/" in rel_posix.lower():
        return f"{rel_posix} (禁止提交认证态目录)"

    return None


def _scan_added_lines_with_regex(diff_text: str) -> list[str]:
    """轻量正则密钥扫描：仅扫描 unified diff 中的新增行。"""
    findings: list[str] = []
    current_file = "<unknown>"
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(added):
                findings.append(f"{current_file}: 命中 {label} 模式")
                break
    return findings


async def check_staged_commit_safety(
    repo_path: Path,
    *,
    max_files: int = 50,
    max_lines: int = 3000,
) -> CommitSafetyReport:
    """Commit 前物理安全闸门：拦截敏感文件/构建产物、超大 diff 与疑似密钥泄露。"""
    root = Path(repo_path).resolve(strict=True)

    rc_names, out_names, err_names = await run_command_in_process_group(
        ["git", "-C", str(root), "diff", "--cached", "--name-only"],
        cwd=root,
        timeout_s=30.0,
    )
    if rc_names != 0:
        return CommitSafetyReport(
            passed=False,
            summary=f"读取暂存区文件清单失败: {err_names.strip()}",
            scanner="none",
        )

    staged_files = [line.strip() for line in out_names.splitlines() if line.strip()]
    file_count = len(staged_files)

    # 1. 硬拦截敏感与产物路径
    blocked_paths: list[str] = []
    for rel in staged_files:
        reason = _is_forbidden_staged_path(rel)
        if reason is not None:
            blocked_paths.append(reason)

    # 2. 体积熔断（文件数 & 增删总行数）
    rc_stat, out_stat, _ = await run_command_in_process_group(
        ["git", "-C", str(root), "diff", "--cached", "--numstat"],
        cwd=root,
        timeout_s=30.0,
    )
    line_changes = 0
    if rc_stat == 0:
        for raw_line in out_stat.splitlines():
            parts = raw_line.split("\t")
            if len(parts) < 3:
                continue
            added_s, deleted_s = parts[0].strip(), parts[1].strip()
            if added_s.isdigit():
                line_changes += int(added_s)
            if deleted_s.isdigit():
                line_changes += int(deleted_s)

    oversized_reason: str | None = None
    if file_count > max_files:
        oversized_reason = (
            f"暂存文件数 {file_count} 超过安全上限 {max_files}，请人工拆分或确认后提交"
        )
    elif line_changes > max_lines:
        oversized_reason = (
            f"暂存变更总行数 {line_changes} 超过安全上限 {max_lines}，请人工确认后提交"
        )

    # 3. 密钥扫描（优先 gitleaks，缺失时降级正则）
    secret_findings: list[str] = []
    scanner = "regex"
    gitleaks_bin = shutil.which("gitleaks")
    if gitleaks_bin:
        scanner = "gitleaks"
        rc_gl, out_gl, err_gl = await run_command_in_process_group(
            [gitleaks_bin, "protect", "--staged", "--no-banner"],
            cwd=root,
            timeout_s=60.0,
        )
        if rc_gl != 0:
            detail = (err_gl or out_gl).strip().splitlines()
            snippet = " | ".join(detail[:3]) if detail else f"exit={rc_gl}"
            secret_findings.append(f"gitleaks 检测到疑似密钥泄露: {snippet}")
    else:
        rc_diff, out_diff, _ = await run_command_in_process_group(
            ["git", "-C", str(root), "diff", "--cached", "-U0"],
            cwd=root,
            timeout_s=30.0,
        )
        if rc_diff == 0 and out_diff:
            secret_findings.extend(_scan_added_lines_with_regex(out_diff))

    passed = not blocked_paths and not secret_findings and oversized_reason is None
    reasons: list[str] = []
    if blocked_paths:
        reasons.append(f"拦截敏感/产物路径 {len(blocked_paths)} 项: {', '.join(blocked_paths)}")
    if oversized_reason:
        reasons.append(oversized_reason)
    if secret_findings:
        reasons.append(f"密钥扫描告警 {len(secret_findings)} 项: {', '.join(secret_findings)}")

    summary = (
        f"Commit 安全闸门通过（{file_count} 文件，{line_changes} 行，扫描器: {scanner}）"
        if passed
        else "Commit 安全闸门阻断：" + "；".join(reasons)
    )
    return CommitSafetyReport(
        passed=passed,
        summary=summary,
        blocked_paths=blocked_paths,
        secret_findings=secret_findings,
        oversized_reason=oversized_reason,
        file_count=file_count,
        line_changes=line_changes,
        scanner=scanner,
    )
