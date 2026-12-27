"""基于 create_sdk_mcp_server 的只读数据库凭证代理 MCP 工具工厂。"""

from __future__ import annotations

import json
from typing import Any

from codebuddy_agent_sdk import create_sdk_mcp_server, tool

from autodeme.db.connector import ReadOnlyDbClient
from autodeme.db.spec import (
    DB_MCP_SERVER_NAME,
    TOOL_DB_DESCRIBE_TABLE,
    TOOL_DB_HEALTH_CHECK,
    TOOL_DB_LIST_TABLES,
    TOOL_DB_QUERY_READONLY,
    DbAccessMode,
    DbProfile,
)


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


def build_db_tool_handlers(
    client: ReadOnlyDbClient,
    profile: DbProfile,
    access_mode: DbAccessMode,
) -> list[Any]:
    """按会话授权粒度裁剪并构建只读数据库 MCP 工具处理器（schema_only 物理不暴露查询工具）。"""
    handlers: list[Any] = []
    if access_mode == DbAccessMode.NONE:
        return handlers

    @tool(
        TOOL_DB_HEALTH_CHECK,
        "无参检测当前会话绑定数据库的只读连通状态（不返回任何 IP、端口、用户名或连接串）。",
        {"type": "object", "properties": {}},
    )
    async def db_health_check(_args: dict[str, Any]) -> dict[str, Any]:
        res = client.health_check(profile)
        return _json_response(res.model_dump(), is_error=not res.ok)

    @tool(
        TOOL_DB_LIST_TABLES,
        "列出当前会话绑定数据库允许访问的表清单（只读元数据，零业务行数据）。",
        {"type": "object", "properties": {}},
    )
    async def db_list_tables(_args: dict[str, Any]) -> dict[str, Any]:
        ok, tables, err = client.list_tables(profile)
        if not ok:
            return _json_response({"ok": False, "error": err}, is_error=True)
        return _json_response({"ok": True, "tables": tables, "count": len(tables)})

    @tool(
        TOOL_DB_DESCRIBE_TABLE,
        "查看指定表的列结构、类型、主键与注释（只读元数据，零业务行数据）。",
        {
            "type": "object",
            "properties": {
                "table_name": {"type": "string", "description": "表名"},
            },
            "required": ["table_name"],
        },
    )
    async def db_describe_table(args: dict[str, Any]) -> dict[str, Any]:
        ok, schema, err = client.describe_table(profile, str(args.get("table_name", "")))
        if not ok or schema is None:
            return _json_response({"ok": False, "error": err}, is_error=True)
        return _json_response({"ok": True, **schema.model_dump()})

    handlers.extend([db_health_check, db_list_tables, db_describe_table])

    if access_mode == DbAccessMode.READONLY_ROWS:

        @tool(
            TOOL_DB_QUERY_READONLY,
            "执行单条只读 SELECT 查询（强制 sqlglot AST 校验、自动 LIMIT 截断与敏感列脱敏）。",
            {
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "单条只读 SELECT 查询语句"},
                },
                "required": ["sql"],
            },
        )
        async def db_query_readonly(args: dict[str, Any]) -> dict[str, Any]:
            res = client.query_readonly(profile, str(args.get("sql", "")))
            return _json_response(res.model_dump(), is_error=not res.ok)

        handlers.append(db_query_readonly)

    return handlers


def build_db_mcp_server(
    client: ReadOnlyDbClient,
    profile: DbProfile,
    access_mode: DbAccessMode,
) -> Any:
    """创建挂载到 CodeBuddyAgentOptions.mcp_servers 的只读 DB 进程内 MCP Server。"""
    handlers = build_db_tool_handlers(client, profile, access_mode)
    return create_sdk_mcp_server(
        name=DB_MCP_SERVER_NAME,
        version="0.1.0",
        tools=handlers,
    )
