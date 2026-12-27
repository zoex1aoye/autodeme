"""CodeBuddy SDK 适配层与可测试 FakeRunner。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from pydantic import BaseModel, Field

from autodeme.compiler.compiler import CompiledNodeRequest, PathGuard
from autodeme.db.spec import DB_MCP_SERVER_NAME
from autodeme.e2e.spec import E2E_MCP_SERVER_NAME
from autodeme.semantic.spec import LSP_MCP_SERVER_NAME
from autodeme.workspace.maven_isolation import check_bash_maven_install_isolation

WRITE_TOOL_NAMES = {"Write", "Edit", "MultiEdit"}
READ_TOOL_NAMES = {"Read"}
LSP_TOOL_PREFIX = f"mcp__{LSP_MCP_SERVER_NAME}__"
DB_TOOL_PREFIX = f"mcp__{DB_MCP_SERVER_NAME}__"
E2E_TOOL_PREFIX = f"mcp__{E2E_MCP_SERVER_NAME}__"
McpServerFactory = Callable[[CompiledNodeRequest, PathGuard], dict[str, Any] | None]

_BLOCKED_DB_CLI_PATTERN = re.compile(
    r"(?:^|[;&|()\s`'\"])(?:mysql|mysqldump|psql|pg_dump|mongosh|redis-cli|sqlplus|sqlcmd|sqlite3)(?=$|[;&|()\s`'\"])",
    re.IGNORECASE,
)
_BLOCKED_ENV_READ_PATTERN = re.compile(
    r"(?:^|[/\s'\"])\.env(?:\.(?!example\b)[a-zA-Z0-9_-]+)?(?=$|[/\s'\"])",
    re.IGNORECASE,
)


def diagnose_sdk_auth_error(error_text: str, *, base_url: str | None = None) -> str:
    """将晦涩的 401 SDK 报错补全为面向用户的端点诊断指引（绝不泄露任何密钥/Token）。"""
    raw = (error_text or "").strip()
    if "401" not in raw and "Authentication required" not in raw:
        return raw
    lower = raw.lower()
    if "codebuddy.ai" in lower and not base_url:
        return (
            f"{raw}\n"
            "💡 诊断提示：检测到请求发往官方国际端点 `codebuddy.ai` 返回 401。"
            "若使用企业账号，请在工作台右上角「⚙ 全局设置 → SDK 端点」配置企业端点"
            "（如 `internet_env=cloudhosted` + 带 `/v2` 的 `base_url`）。"
        )
    target = base_url or "当前端点"
    return (
        f"{raw}\n"
        f"💡 诊断提示：端点 `{target}` 认证失败（401），请重新执行 `/login` "
        "或在「⚙ 全局设置 → SDK 端点」更新 API Key。"
    )


_BLOCKED_SETX_PATH_PATTERN = re.compile(
    r"\bsetx(?:\.exe)?\b(?:\s+/[mM])?\s+PATH\b",
    re.IGNORECASE,
)


def check_bash_db_command(command: str) -> tuple[bool, str]:
    """Bash 防火墙：禁止模型绕过代理直连数据库 CLI 或直接读取 .env* 凭证文件。"""
    raw = (command or "").strip()
    if not raw:
        return True, ""
    if _BLOCKED_DB_CLI_PATTERN.search(raw):
        return (
            False,
            "拒绝在 Bash 中直接调用数据库客户端 CLI（请改用只读 MCP 工具 autodeme_db）",
        )
    if _BLOCKED_ENV_READ_PATTERN.search(raw):
        return (
            False,
            "拒绝在 Bash 中访问敏感凭证文件（.env*）",
        )
    if _BLOCKED_SETX_PATH_PATTERN.search(raw):
        return (
            False,
            "拒绝执行 setx PATH（可能触发 Windows 1024 字符截断并破坏宿主全局环境）",
        )
    ok_mvn, mvn_reason = check_bash_maven_install_isolation(raw)
    if not ok_mvn:
        return False, mvn_reason
    return True, ""


_PROGRESS_REDACT_PATTERNS: tuple[str, ...] = (
    "api_key",
    "auth_token",
    "authorization:",
    "bearer ",
)


def _redact_progress_text(text: str, *, max_len: int | None = None) -> str:
    """对进度事件文本做基础凭证脱敏与长度截断。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    if any(pattern in lowered for pattern in _PROGRESS_REDACT_PATTERNS):
        return "[REDACTED]"
    if max_len is not None and len(raw) > max_len:
        return raw[:max_len]
    return raw


class ProgressEvent(BaseModel):
    """节点执行过程中的轻量脱敏进度事件。"""

    node_id: str
    kind: str  # "tool_use" | "blocked_write" | "assistant" | "result" | "error"
    message: str
    turn: int = 0
    detail: str = ""


class NodeRunOutput(BaseModel):
    """SDK 适配层归一化后的单节点执行输出。"""

    ok: bool
    summary: str
    final_text: str = ""
    session_id: str | None = None
    num_turns: int = 0
    modified_files: list[str] = Field(default_factory=list)
    blocked_writes: list[str] = Field(default_factory=list)
    raw_log: str = ""
    error: str | None = None


class AgentRunner(Protocol):
    """节点执行器抽象协议：工作流层只依赖此协议，不直接耦合具体 SDK。"""

    async def run_node(self, request: CompiledNodeRequest) -> NodeRunOutput: ...


class CodeBuddyRunner:
    """基于 codebuddy-agent-sdk 的真实节点执行器（一节点一独立 Session）。"""

    def __init__(
        self,
        *,
        mcp_server_factory: McpServerFactory | None = None,
        progress_callback: Callable[[ProgressEvent], None] | None = None,
    ) -> None:
        self._mcp_server_factory = mcp_server_factory
        self._progress_callback = progress_callback

    def set_progress_callback(self, cb: Callable[[ProgressEvent], None] | None) -> None:
        """设置或清除节点执行进度回调。"""
        self._progress_callback = cb

    def _emit_progress(
        self,
        node_id: str,
        kind: str,
        message: str,
        *,
        turn: int = 0,
        detail: str = "",
        max_message_len: int | None = None,
    ) -> None:
        cb = self._progress_callback
        if cb is None:
            return
        event = ProgressEvent(
            node_id=node_id,
            kind=kind,
            message=_redact_progress_text(message, max_len=max_message_len),
            turn=turn,
            detail=_redact_progress_text(detail),
        )
        try:
            cb(event)
        except Exception:
            # 回调异常绝不能影响节点主执行流
            return

    async def run_node(self, request: CompiledNodeRequest) -> NodeRunOutput:
        from codebuddy_agent_sdk import (
            AssistantMessage,
            CodeBuddyAgentOptions,
            HookMatcher,
            PermissionResultAllow,
            PermissionResultDeny,
            ResultMessage,
            TextBlock,
            ToolUseBlock,
            query,
        )

        guard = PathGuard(
            request.cwd,
            allowed_write_paths=request.allowed_write_paths,
            forbidden_paths=request.forbidden_paths,
            allowed_read_roots=request.allowed_read_roots,
            allowed_temp_roots=request.allowed_temp_paths,
            allowed_artifact_files=request.allowed_artifact_files,
        )
        blocked_writes: list[str] = []
        modified_files: list[str] = []
        log_lines: list[str] = []

        async def pre_tool_hook(
            input_data: dict[str, Any], _tool_use_id: str | None, _context: Any
        ) -> dict[str, Any]:
            tool_name = str(input_data.get("tool_name", ""))
            tool_input = input_data.get("tool_input", {}) or {}
            log_lines.append(f"[PreToolUse] tool={tool_name} keys={list(tool_input.keys())}")
            if tool_name in WRITE_TOOL_NAMES:
                target = str(tool_input.get("file_path") or tool_input.get("path") or "")
                allowed, detail = guard.check_write(target)
                if not allowed:
                    blocked_writes.append(f"{tool_name}:{target} ({detail})")
                    log_lines.append(f"[PreToolUse:DENY] {detail}")
                    self._emit_progress(
                        request.node_id,
                        "blocked_write",
                        f"{tool_name}:{target}",
                        detail=detail,
                    )
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": detail,
                        }
                    }
                if detail not in modified_files:
                    modified_files.append(detail)
            elif tool_name in READ_TOOL_NAMES:
                target = str(tool_input.get("file_path") or tool_input.get("path") or "")
                if target:
                    allowed, detail = guard.check_read(target)
                    if not allowed:
                        log_lines.append(f"[PreToolUse:DENY:READ] {detail}")
                        return {
                            "hookSpecificOutput": {
                                "hookEventName": "PreToolUse",
                                "permissionDecision": "deny",
                                "permissionDecisionReason": detail,
                            }
                        }
            elif tool_name == "Bash":
                cmd = str(tool_input.get("command") or "")
                allowed, detail = check_bash_db_command(cmd)
                if not allowed:
                    log_lines.append(f"[PreToolUse:DENY:BASH_DB] {detail}")
                    return {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": detail,
                        }
                    }
            elif tool_name.startswith(LSP_TOOL_PREFIX):
                log_lines.append(f"[PreToolUse:LSP:ALLOW] tool={tool_name}")
            elif tool_name.startswith(DB_TOOL_PREFIX):
                # 仅记录工具名，严禁记录 SQL 参数、凭证或行数据回显
                log_lines.append(f"[PreToolUse:DB:ALLOW] tool={tool_name}")
            elif tool_name.startswith(E2E_TOOL_PREFIX):
                # 仅记录工具名，严禁记录表单填充敏感值、Cookie 或 Token
                log_lines.append(f"[PreToolUse:E2E:ALLOW] tool={tool_name}")
            return {"continue_": True}

        async def can_use_tool_cb(tool_name: str, input_data: dict[str, Any], _opts: Any):
            if tool_name in WRITE_TOOL_NAMES:
                target = str(input_data.get("file_path") or input_data.get("path") or "")
                allowed, detail = guard.check_write(target)
                if not allowed:
                    blocked_writes.append(f"{tool_name}:{target} ({detail})")
                    log_lines.append(f"[can_use_tool:DENY] {detail}")
                    self._emit_progress(
                        request.node_id,
                        "blocked_write",
                        f"{tool_name}:{target}",
                        detail=detail,
                    )
                    return PermissionResultDeny(message=detail)
            elif tool_name in READ_TOOL_NAMES:
                target = str(input_data.get("file_path") or input_data.get("path") or "")
                if target:
                    allowed, detail = guard.check_read(target)
                    if not allowed:
                        log_lines.append(f"[can_use_tool:DENY:READ] {detail}")
                        return PermissionResultDeny(message=detail)
            elif tool_name == "Bash":
                cmd = str(input_data.get("command") or "")
                allowed, detail = check_bash_db_command(cmd)
                if not allowed:
                    log_lines.append(f"[can_use_tool:DENY:BASH_DB] {detail}")
                    return PermissionResultDeny(message=detail)
            return PermissionResultAllow()

        mcp_servers: dict[str, Any] = {}
        if (
            self._mcp_server_factory is not None
            and (request.lsp_enabled or request.db_enabled or request.e2e_enabled)
            and request.node_id != "__title__"
        ):
            created = self._mcp_server_factory(request, guard)
            if created:
                mcp_servers.update(created)

        stderr_lines: list[str] = []

        def _on_stderr(line: str) -> None:
            cleaned = line.rstrip("\r\n")
            if not cleaned:
                return
            # 简单脱敏，避免 SDK stderr 回显 token/api_key/authorization
            lowered = cleaned.lower()
            if any(k in lowered for k in ("api_key", "auth_token", "authorization:", "bearer ")):
                cleaned = "[REDACTED stderr line]"
            if len(stderr_lines) < 200:
                stderr_lines.append(cleaned[:500])

        options = CodeBuddyAgentOptions(
            cwd=request.cwd,
            model=request.model,
            env=request.env,
            stderr=_on_stderr,
            setting_sources=None,  # 强制不加载宿主全局记忆与配置
            persist_session=False,  # 一节点一 session，不落盘本地 transcript
            system_prompt=request.system_prompt,
            tools=request.tools,
            allowed_tools=request.allowed_tools,
            disallowed_tools=request.disallowed_tools,
            permission_mode=request.permission_mode,  # type: ignore[arg-type]
            max_turns=request.max_turns,
            mcp_servers=mcp_servers,
            # 实测验证：HookMatcher 必须用 matcher=None 才能匹配全部工具调用
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_hook])]},
            can_use_tool=can_use_tool_cb,
        )

        last_text = ""
        session_id: str | None = None
        num_turns = 0
        is_error = False

        try:
            async for msg in query(prompt=request.task_prompt, options=options):
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, ToolUseBlock):
                            log_lines.append(f"[ToolUse] {block.name}")
                            self._emit_progress(request.node_id, "tool_use", block.name)
                        elif isinstance(block, TextBlock) and block.text.strip():
                            last_text = block.text.strip()
                            log_lines.append(f"[Assistant] {last_text}")
                            self._emit_progress(
                                request.node_id,
                                "assistant",
                                last_text,
                                max_message_len=120,
                            )
                elif isinstance(msg, ResultMessage):
                    session_id = msg.session_id
                    num_turns = msg.num_turns
                    is_error = bool(msg.is_error)
                    log_lines.append(
                        f"[Result] is_error={is_error} num_turns={num_turns} session={session_id}"
                    )
                    self._emit_progress(
                        request.node_id,
                        "result",
                        f"is_error={is_error} num_turns={num_turns}",
                        turn=num_turns,
                    )
        except Exception as exc:
            friendly = diagnose_sdk_auth_error(
                str(exc), base_url=request.env.get("CODEBUDDY_BASE_URL")
            )
            log_lines.append(f"[Exception] {type(exc).__name__}: {exc}")
            self._emit_progress(
                request.node_id,
                "error",
                f"{type(exc).__name__}: {friendly}",
                turn=num_turns,
            )
            if stderr_lines:
                log_lines.append("[Stderr]\n" + "\n".join(stderr_lines))
            return NodeRunOutput(
                ok=False,
                summary=f"SDK 执行异常: {friendly}",
                session_id=session_id,
                num_turns=num_turns,
                modified_files=modified_files,
                blocked_writes=blocked_writes,
                raw_log="\n".join(log_lines),
                error=friendly,
            )

        if stderr_lines:
            log_lines.append("[Stderr]\n" + "\n".join(stderr_lines))
        return NodeRunOutput(
            ok=not is_error,
            summary=last_text[:300] if last_text else "节点执行完成",
            final_text=last_text,
            session_id=session_id,
            num_turns=num_turns,
            modified_files=modified_files,
            blocked_writes=blocked_writes,
            raw_log="\n".join(log_lines),
            error="SDK 返回 is_error=True" if is_error else None,
        )


FakeHandler = Callable[[CompiledNodeRequest, PathGuard], Awaitable[NodeRunOutput] | NodeRunOutput]


class FakeRunner:
    """离线测试用 FakeRunner：无需联网与凭据，同样严格走 PathGuard 边界校验。"""

    def __init__(self, handler: FakeHandler) -> None:
        self._handler = handler
        self.recorded_requests: list[CompiledNodeRequest] = []

    async def run_node(self, request: CompiledNodeRequest) -> NodeRunOutput:
        self.recorded_requests.append(request)
        guard = PathGuard(
            request.cwd,
            allowed_write_paths=request.allowed_write_paths,
            forbidden_paths=request.forbidden_paths,
            allowed_read_roots=request.allowed_read_roots,
            allowed_temp_roots=request.allowed_temp_paths,
            allowed_artifact_files=request.allowed_artifact_files,
        )
        res = self._handler(request, guard)
        if isinstance(res, NodeRunOutput):
            return res
        return await res
