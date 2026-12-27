"""基于 create_sdk_mcp_server 的窄 E2E 验收 MCP 工具（封装 agent-browser 与 Hurl）。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from codebuddy_agent_sdk import create_sdk_mcp_server, tool

from autodeme.e2e.guard import extract_origin, redact_sensitive_text, validate_e2e_url
from autodeme.e2e.spec import (
    E2E_MCP_SERVER_NAME,
    TOOL_E2E_CLICK,
    TOOL_E2E_FILL,
    TOOL_E2E_OPEN,
    TOOL_E2E_RUN_HURL,
    TOOL_E2E_SCREENSHOT,
    TOOL_E2E_SERVICE_STATUS,
    TOOL_E2E_SNAPSHOT,
    E2EPolicy,
    RuntimeLease,
)
from autodeme.workspace.git_safety import run_command_in_process_group


def _json_response(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            }
        ],
        "isError": is_error,
    }


def build_e2e_tool_handlers(
    *,
    lease: RuntimeLease,
    workspace_root: Path,
    allowed_origins: list[str] | None = None,
    policy: E2EPolicy | None = None,
    artifact_dir: Path | None = None,
    secret_vars: dict[str, str] | None = None,
) -> list[Any]:
    """构建带步数/截图预算、域名白名单与脱敏保护的窄 E2E MCP 工具列表。"""
    eff_policy = policy or E2EPolicy()
    eff_origins: list[str] = list(allowed_origins or [])
    for url in [lease.base_url, *lease.service_urls.values()]:
        orig = extract_origin(url)
        if orig and orig not in eff_origins:
            eff_origins.append(orig)
    allowed_domains = sorted(
        {urlparse(o).hostname for o in eff_origins if urlparse(o).hostname} - {None}
    )
    out_dir = artifact_dir or (workspace_root / ".autodeme" / "e2e_artifacts" / lease.lease_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    session_name = f"autodeme-{lease.lease_id}"
    counters = {"steps": 0, "screenshots": 0}

    def _consume_step() -> str | None:
        if counters["steps"] >= eff_policy.max_browser_steps:
            return f"已达到单次验收浏览器步数上限 ({eff_policy.max_browser_steps})"
        counters["steps"] += 1
        return None

    async def _run_ab(args: list[str], timeout_s: float = 30.0) -> tuple[int, str, str]:
        if shutil.which("agent-browser") is None:
            return 127, "", "本机未检测到 `agent-browser` CLI"
        cmd = ["agent-browser", "--session", session_name, *args]
        return await run_command_in_process_group(cmd, cwd=workspace_root, timeout_s=timeout_s)

    @tool(
        TOOL_E2E_SERVICE_STATUS,
        "查看当前会话 E2E 被测服务的地址与健康状态（不含任何凭证或原始日志）。",
        {"type": "object", "properties": {}},
    )
    async def e2e_service_status(_args: dict[str, Any]) -> dict[str, Any]:
        return _json_response(
            {
                "ok": True,
                "base_url": lease.base_url,
                "network_policy": lease.network_policy.value,
                "service_urls": lease.service_urls,
                "allowed_origins": eff_origins,
                "remaining_steps": eff_policy.max_browser_steps - counters["steps"],
                "remaining_screenshots": eff_policy.max_screenshots - counters["screenshots"],
            }
        )

    @tool(
        TOOL_E2E_OPEN,
        "打开白名单内的被测页面 URL（强制 origin 白名单、高危认证路由拦截与步数预算）。",
        {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "完整 http/https URL"}},
            "required": ["url"],
        },
    )
    async def e2e_open(args: dict[str, Any]) -> dict[str, Any]:
        err_budget = _consume_step()
        if err_budget:
            return _json_response({"ok": False, "error": err_budget}, is_error=True)
        url = str(args.get("url", ""))
        ok_url, detail = validate_e2e_url(
            url,
            allowed_origins=eff_origins,
            policy=lease.network_policy,
            blocked_paths=eff_policy.blocked_auth_paths,
        )
        if not ok_url:
            return _json_response({"ok": False, "error": detail}, is_error=True)
        cli_args = ["open", url]
        if allowed_domains:
            cli_args = ["--allowed-domains", ",".join(allowed_domains), *cli_args]
        rc, out, err = await _run_ab(cli_args)
        if rc != 0:
            return _json_response(
                {"ok": False, "error": redact_sensitive_text((err or out).strip()[:400])},
                is_error=True,
            )
        return _json_response({"ok": True, "summary": redact_sensitive_text(out.strip()[:300])})

    @tool(
        TOOL_E2E_SNAPSHOT,
        "获取当前页面紧凑无障碍树快照（超预算自动落盘并返回摘要路径）。",
        {"type": "object", "properties": {}},
    )
    async def e2e_snapshot(_args: dict[str, Any]) -> dict[str, Any]:
        err_budget = _consume_step()
        if err_budget:
            return _json_response({"ok": False, "error": err_budget}, is_error=True)
        rc, out, err = await _run_ab(["snapshot", "-i"])
        if rc != 0:
            return _json_response(
                {"ok": False, "error": redact_sensitive_text((err or out).strip()[:400])},
                is_error=True,
            )
        cleaned = redact_sensitive_text(out)
        if len(cleaned) <= eff_policy.max_snapshot_chars:
            return _json_response({"ok": True, "snapshot": cleaned, "truncated": False})
        snap_file = out_dir / f"snapshot_{counters['steps']:02d}.txt"
        snap_file.write_text(cleaned, encoding="utf-8")
        return _json_response(
            {
                "ok": True,
                "snapshot": cleaned[: eff_policy.max_snapshot_chars],
                "truncated": True,
                "full_snapshot_path": str(snap_file),
            }
        )

    @tool(
        TOOL_E2E_CLICK,
        "点击当前页面引用元素（如 @e1）。",
        {
            "type": "object",
            "properties": {"ref": {"type": "string", "description": "元素短引用，如 @e1"}},
            "required": ["ref"],
        },
    )
    async def e2e_click(args: dict[str, Any]) -> dict[str, Any]:
        err_budget = _consume_step()
        if err_budget:
            return _json_response({"ok": False, "error": err_budget}, is_error=True)
        ref = str(args.get("ref", "")).strip()
        if not ref.startswith("@"):
            ref = f"@{ref}"
        rc, out, err = await _run_ab(["click", ref])
        return _json_response(
            {
                "ok": rc == 0,
                "summary": redact_sensitive_text((out if rc == 0 else err or out).strip()[:300]),
            },
            is_error=rc != 0,
        )

    @tool(
        TOOL_E2E_FILL,
        "向指定表单引用元素填充文本（如 @e2）。",
        {
            "type": "object",
            "properties": {
                "ref": {"type": "string", "description": "元素短引用，如 @e2"},
                "value": {"type": "string", "description": "要填充的非敏感文本"},
            },
            "required": ["ref", "value"],
        },
    )
    async def e2e_fill(args: dict[str, Any]) -> dict[str, Any]:
        err_budget = _consume_step()
        if err_budget:
            return _json_response({"ok": False, "error": err_budget}, is_error=True)
        ref = str(args.get("ref", "")).strip()
        if not ref.startswith("@"):
            ref = f"@{ref}"
        rc, out, err = await _run_ab(["fill", ref, str(args.get("value", ""))])
        return _json_response(
            {
                "ok": rc == 0,
                "summary": redact_sensitive_text((out if rc == 0 else err or out).strip()[:300]),
            },
            is_error=rc != 0,
        )

    @tool(
        TOOL_E2E_SCREENSHOT,
        "截取当前页面并落盘（仅返回路径，不回流 base64，受 max_screenshots 上限约束）。",
        {
            "type": "object",
            "properties": {"label": {"type": "string", "description": "截图短标识"}},
        },
    )
    async def e2e_screenshot(args: dict[str, Any]) -> dict[str, Any]:
        if counters["screenshots"] >= eff_policy.max_screenshots:
            return _json_response(
                {"ok": False, "error": f"已达到截图上限 ({eff_policy.max_screenshots})"},
                is_error=True,
            )
        counters["screenshots"] += 1
        label = "".join(c for c in str(args.get("label", "shot")) if c.isalnum() or c in "-_")
        shot_path = out_dir / f"shot_{counters['screenshots']:02d}_{label or 'shot'}.png"
        rc, out, err = await _run_ab(["screenshot", str(shot_path)])
        if rc != 0:
            return _json_response(
                {"ok": False, "error": redact_sensitive_text((err or out).strip()[:300])},
                is_error=True,
            )
        return _json_response({"ok": True, "path": str(shot_path)})

    @tool(
        TOOL_E2E_RUN_HURL,
        "执行项目内指定 `.hurl` 接口断言文件（自动注入 base_url/服务地址与脱敏密钥变量）。",
        {
            "type": "object",
            "properties": {"file_rel": {"type": "string", "description": "项目内 .hurl 相对路径"}},
            "required": ["file_rel"],
        },
    )
    async def e2e_run_hurl(args: dict[str, Any]) -> dict[str, Any]:
        if shutil.which("hurl") is None:
            return _json_response(
                {
                    "ok": False,
                    "error": "本机未安装 `hurl` CLI（可选安装：brew install hurl）",
                },
                is_error=True,
            )
        rel = str(args.get("file_rel", "")).strip()
        target = (workspace_root / rel).resolve()
        try:
            target.relative_to(workspace_root.resolve())
        except ValueError:
            return _json_response({"ok": False, "error": "拒绝越界 .hurl 路径"}, is_error=True)
        if target.suffix.lower() != ".hurl" or not target.is_file():
            return _json_response(
                {"ok": False, "error": f"无效的 .hurl 文件: {rel}"}, is_error=True
            )

        cmd = ["hurl", "--test", "--variable", f"base_url={lease.base_url}"]
        for sid, surl in lease.service_urls.items():
            cmd.extend(["--variable", f"{sid}_url={surl}"])
        for sk, sv in (secret_vars or {}).items():
            cmd.extend(["--secret", f"{sk}={sv}"])
        cmd.append(str(target))
        rc, out, err = await run_command_in_process_group(cmd, cwd=workspace_root, timeout_s=60.0)
        report_file = out_dir / f"hurl_{target.stem}.log"
        report_file.write_text(redact_sensitive_text(f"{out}\n{err}"), encoding="utf-8")
        return _json_response(
            {
                "ok": rc == 0,
                "exit_code": rc,
                "report_path": str(report_file),
                "summary": redact_sensitive_text((err or out).strip()[:400]),
            },
            is_error=rc != 0,
        )

    return [
        e2e_service_status,
        e2e_open,
        e2e_snapshot,
        e2e_click,
        e2e_fill,
        e2e_screenshot,
        e2e_run_hurl,
    ]


def build_e2e_mcp_server(
    *,
    lease: RuntimeLease,
    workspace_root: Path,
    allowed_origins: list[str] | None = None,
    policy: E2EPolicy | None = None,
    artifact_dir: Path | None = None,
    secret_vars: dict[str, str] | None = None,
) -> Any:
    """创建挂载到 CodeBuddyAgentOptions.mcp_servers 的进程内 E2E 验收 MCP Server。"""
    handlers = build_e2e_tool_handlers(
        lease=lease,
        workspace_root=workspace_root,
        allowed_origins=allowed_origins,
        policy=policy,
        artifact_dir=artifact_dir,
        secret_vars=secret_vars,
    )
    return create_sdk_mcp_server(
        name=E2E_MCP_SERVER_NAME,
        version="0.1.0",
        tools=handlers,
    )
