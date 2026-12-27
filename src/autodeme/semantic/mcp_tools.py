"""基于 codebuddy-agent-sdk create_sdk_mcp_server 的进程内只读 LSP MCP 工具工厂。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from codebuddy_agent_sdk import create_sdk_mcp_server, tool

from autodeme.compiler.compiler import PathGuard
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.spec import (
    LSP_MCP_SERVER_NAME,
    TOOL_LSP_DEFINITION,
    TOOL_LSP_DIAGNOSTICS,
    TOOL_LSP_FIND_SYMBOL,
    TOOL_LSP_REFERENCES,
    TOOL_LSP_REFRESH,
    LspConfig,
    SemanticQueryResult,
)

MAX_SEMANTIC_ITEMS = 50


def _text_response(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ],
        "isError": is_error,
    }


def _filter_result_by_guard(
    result: SemanticQueryResult,
    guard: PathGuard,
    *,
    max_items: int = MAX_SEMANTIC_ITEMS,
) -> SemanticQueryResult:
    """对 LSP 返回的每一条路径执行 PathGuard.check_read() 过滤，防止敏感路径泄露。"""
    filtered_count = 0
    truncated = False

    locations = []
    for loc in result.locations:
        allowed, _ = guard.check_read(loc.file_path)
        if not allowed:
            filtered_count += 1
            continue
        if len(locations) >= max_items:
            truncated = True
            break
        locations.append(loc)

    symbols = []
    for sym in result.symbols:
        allowed, _ = guard.check_read(sym.location.file_path)
        if not allowed:
            filtered_count += 1
            continue
        if len(symbols) >= max_items:
            truncated = True
            break
        symbols.append(sym)

    diagnostics = []
    for diag in result.diagnostics:
        allowed, _ = guard.check_read(diag.file_path)
        if not allowed:
            filtered_count += 1
            continue
        if len(diagnostics) >= max_items:
            truncated = True
            break
        diagnostics.append(diag)

    return result.model_copy(
        update={
            "locations": locations,
            "symbols": symbols,
            "diagnostics": diagnostics,
            "filtered_out_of_bounds": result.filtered_out_of_bounds + filtered_count,
            "truncated": result.truncated or truncated,
        }
    )


def build_lsp_tool_handlers(
    manager: LspClientManager,
    project_id: str,
    workspace_root: str | Path,
    config: LspConfig,
    guard: PathGuard,
    reference_repos: dict[str, tuple[str | Path, LspConfig]] | None = None,
) -> list[Any]:
    """构建 5 个受双重 PathGuard 保护的只读语义工具处理器（支持可选参考仓库 alias 路由）。"""
    ref_map = reference_repos or {}

    def _resolve_target(raw_repo: Any) -> tuple[str | Path, LspConfig, bool, str | None]:
        repo = str(raw_repo).strip() if raw_repo is not None else ""
        if not repo:
            return workspace_root, config, False, None
        entry = ref_map.get(repo)
        if entry is None:
            return workspace_root, config, False, f"未挂载或未知参考仓库别名: {repo}"
        ref_root, ref_config = entry
        return ref_root, ref_config, True, None

    def _check_repo_path(
        raw_path: str | Path,
        target_root: str | Path,
        is_ref: bool,
    ) -> tuple[bool, str]:
        p = Path(raw_path)
        candidate = (Path(target_root) / p) if (is_ref and not p.is_absolute()) else p
        return guard.check_read(candidate)

    @tool(
        TOOL_LSP_FIND_SYMBOL,
        "按名称查找工作区或文件内的代码符号（只读，受路径边界保护）。",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "符号名称关键词"},
                "file_path": {
                    "type": "string",
                    "description": "可选，项目内文件路径（传入时只查该文件）",
                },
                "repo": {
                    "type": "string",
                    "description": "可选，已挂载的只读参考仓库别名（省略时查当前工作区）",
                },
            },
            "required": ["query"],
        },
    )
    async def lsp_find_symbol(args: dict[str, Any]) -> dict[str, Any]:
        target_root, target_cfg, is_ref, repo_err = _resolve_target(args.get("repo"))
        if repo_err is not None:
            return _text_response({"ok": False, "error": repo_err}, is_error=True)
        query = str(args.get("query", ""))
        raw_path = args.get("file_path")
        target_path: str | None = None
        if raw_path:
            ok, reason = _check_repo_path(str(raw_path), target_root, is_ref)
            if not ok:
                return _text_response(
                    {"ok": False, "operation": "find_symbol", "error": reason},
                    is_error=True,
                )
            target_path = reason
        raw_res = await manager.query_symbol(
            project_id,
            target_root,
            target_cfg,
            query,
            file_path=target_path,
            low_priority=is_ref,
        )
        safe_res = _filter_result_by_guard(raw_res, guard)
        return _text_response(safe_res.model_dump(), is_error=not safe_res.ok)

    @tool(
        TOOL_LSP_DEFINITION,
        "跳转到指定文件行列位置的符号定义（1-indexed，只读）。",
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "项目内文件路径"},
                "line": {"type": "integer", "description": "1-indexed 行号"},
                "character": {"type": "integer", "description": "1-indexed 列号"},
                "repo": {
                    "type": "string",
                    "description": "可选，已挂载的只读参考仓库别名（省略时查当前工作区）",
                },
            },
            "required": ["file_path", "line", "character"],
        },
    )
    async def lsp_definition(args: dict[str, Any]) -> dict[str, Any]:
        target_root, target_cfg, is_ref, repo_err = _resolve_target(args.get("repo"))
        if repo_err is not None:
            return _text_response({"ok": False, "error": repo_err}, is_error=True)
        raw_path = str(args.get("file_path", ""))
        ok, reason = _check_repo_path(raw_path, target_root, is_ref)
        if not ok:
            return _text_response(
                {"ok": False, "operation": "definition", "error": reason},
                is_error=True,
            )
        raw_res = await manager.query_definition(
            project_id,
            target_root,
            target_cfg,
            reason,
            int(args.get("line", 1)),
            int(args.get("character", 1)),
            low_priority=is_ref,
        )
        safe_res = _filter_result_by_guard(raw_res, guard)
        return _text_response(safe_res.model_dump(), is_error=not safe_res.ok)

    @tool(
        TOOL_LSP_REFERENCES,
        "查找指定文件行列位置的符号引用列表（1-indexed，只读）。",
        {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "项目内文件路径"},
                "line": {"type": "integer", "description": "1-indexed 行号"},
                "character": {"type": "integer", "description": "1-indexed 列号"},
                "include_declaration": {
                    "type": "boolean",
                    "description": "是否包含定义本身（默认 false）",
                },
                "repo": {
                    "type": "string",
                    "description": "可选，已挂载的只读参考仓库别名（省略时查当前工作区）",
                },
            },
            "required": ["file_path", "line", "character"],
        },
    )
    async def lsp_references(args: dict[str, Any]) -> dict[str, Any]:
        target_root, target_cfg, is_ref, repo_err = _resolve_target(args.get("repo"))
        if repo_err is not None:
            return _text_response({"ok": False, "error": repo_err}, is_error=True)
        raw_path = str(args.get("file_path", ""))
        ok, reason = _check_repo_path(raw_path, target_root, is_ref)
        if not ok:
            return _text_response(
                {"ok": False, "operation": "references", "error": reason},
                is_error=True,
            )
        raw_res = await manager.query_references(
            project_id,
            target_root,
            target_cfg,
            reason,
            int(args.get("line", 1)),
            int(args.get("character", 1)),
            include_declaration=bool(args.get("include_declaration", False)),
            low_priority=is_ref,
        )
        safe_res = _filter_result_by_guard(raw_res, guard)
        return _text_response(safe_res.model_dump(), is_error=not safe_res.ok)

    @tool(
        TOOL_LSP_DIAGNOSTICS,
        "读取当前工作区或指定文件的语言服务器诊断信息（只读）。",
        {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "可选，项目内文件路径（省略时返回已缓存的全部诊断）",
                },
                "repo": {
                    "type": "string",
                    "description": "可选，已挂载的只读参考仓库别名（省略时查当前工作区）",
                },
            },
        },
    )
    async def lsp_diagnostics(args: dict[str, Any]) -> dict[str, Any]:
        target_root, target_cfg, is_ref, repo_err = _resolve_target(args.get("repo"))
        if repo_err is not None:
            return _text_response({"ok": False, "error": repo_err}, is_error=True)
        raw_path = args.get("file_path")
        target_path: str | None = None
        if raw_path:
            ok, reason = _check_repo_path(str(raw_path), target_root, is_ref)
            if not ok:
                return _text_response(
                    {"ok": False, "operation": "diagnostics", "error": reason},
                    is_error=True,
                )
            target_path = reason
        raw_res = await manager.query_diagnostics(
            project_id,
            target_root,
            target_cfg,
            file_path=target_path,
            low_priority=is_ref,
        )
        safe_res = _filter_result_by_guard(raw_res, guard)
        return _text_response(safe_res.model_dump(), is_error=not safe_res.ok)

    @tool(
        TOOL_LSP_REFRESH,
        "显式刷新/重启当前工作区的语言服务器，清除因回退或批量改动导致的陈旧索引与诊断缓存。",
        {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "可选，项目内文件路径（传入时仅刷新对应语言的 LSP）",
                },
                "restart": {
                    "type": "boolean",
                    "description": "停止后是否立即重启预热（默认 true；false 则下次查询再懒启动）",
                },
                "repo": {
                    "type": "string",
                    "description": "可选，已挂载的只读参考仓库别名（省略时查当前工作区）",
                },
            },
        },
    )
    async def lsp_refresh(args: dict[str, Any]) -> dict[str, Any]:
        target_root, target_cfg, is_ref, repo_err = _resolve_target(args.get("repo"))
        if repo_err is not None:
            return _text_response({"ok": False, "error": repo_err}, is_error=True)
        raw_path = args.get("file_path")
        target_path: str | None = None
        if raw_path:
            ok, reason = _check_repo_path(str(raw_path), target_root, is_ref)
            if not ok:
                return _text_response(
                    {"ok": False, "operation": "refresh", "error": reason},
                    is_error=True,
                )
            target_path = reason
        restart = bool(args.get("restart", True))
        payload = await manager.refresh_client(
            project_id,
            target_root,
            target_cfg,
            file_path=target_path,
            restart=restart,
            low_priority=is_ref,
        )
        return _text_response(payload, is_error=not bool(payload.get("ok")))

    return [lsp_find_symbol, lsp_definition, lsp_references, lsp_diagnostics, lsp_refresh]


def build_lsp_mcp_server(
    manager: LspClientManager,
    project_id: str,
    workspace_root: str | Path,
    config: LspConfig,
    guard: PathGuard,
    reference_repos: dict[str, tuple[str | Path, LspConfig]] | None = None,
) -> Any:
    """创建挂载到 CodeBuddyAgentOptions.mcp_servers 的只读进程内 MCP Server。"""
    handlers = build_lsp_tool_handlers(
        manager,
        project_id,
        workspace_root,
        config,
        guard,
        reference_repos=reference_repos,
    )
    return create_sdk_mcp_server(
        name=LSP_MCP_SERVER_NAME,
        version="0.1.0",
        tools=handlers,
    )
