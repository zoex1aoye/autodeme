"""只读数据库凭证代理的核心配置模型、安全结果枚举与 MCP 工具常量。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

DB_MCP_SERVER_NAME = "autodeme_db"

TOOL_DB_HEALTH_CHECK = "db_health_check"
TOOL_DB_LIST_TABLES = "db_list_tables"
TOOL_DB_DESCRIBE_TABLE = "db_describe_table"
TOOL_DB_QUERY_READONLY = "db_query_readonly"

DB_SCHEMA_TOOL_NAMES: tuple[str, ...] = (
    TOOL_DB_HEALTH_CHECK,
    TOOL_DB_LIST_TABLES,
    TOOL_DB_DESCRIBE_TABLE,
)

DB_ALL_RAW_TOOL_NAMES: tuple[str, ...] = (
    *DB_SCHEMA_TOOL_NAMES,
    TOOL_DB_QUERY_READONLY,
)

DB_SCHEMA_MCP_TOOLS: list[str] = [
    f"mcp__{DB_MCP_SERVER_NAME}__{name}" for name in DB_SCHEMA_TOOL_NAMES
]
DB_ALL_MCP_TOOLS: list[str] = [
    f"mcp__{DB_MCP_SERVER_NAME}__{name}" for name in DB_ALL_RAW_TOOL_NAMES
]

DEFAULT_MASK_COLUMNS: tuple[str, ...] = (
    "password",
    "passwd",
    "pwd",
    "hash",
    "salt",
    "token",
    "secret",
    "api_key",
    "apikey",
    "phone",
    "mobile",
    "email",
    "id_card",
    "idcard",
    "bank_card",
)


class DbEnvTier(StrEnum):
    """数据库环境等级（显式禁止连接生产环境）。"""

    LOCAL = "local"
    DEV = "dev"
    TEST = "test"
    PROD_BLOCKED = "prod_blocked"


class DbAccessMode(StrEnum):
    """会话级数据库访问粒度。"""

    NONE = "none"
    SCHEMA_ONLY = "schema_only"
    READONLY_ROWS = "readonly_rows"


class DbDialect(StrEnum):
    """支持的只读 SQL 方言。"""

    SQLITE = "sqlite"
    MYSQL = "mysql"
    POSTGRES = "postgres"


class DbHealthCode(StrEnum):
    """固定安全错误枚举：绝不向 Agent 透传驱动原文、IP、端口或连接串。"""

    OK = "OK"
    AUTH_FAILED = "AUTH_FAILED"
    NETWORK_UNREACHABLE = "NETWORK_UNREACHABLE"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    CONFIG_MISSING = "CONFIG_MISSING"
    PROD_BLOCKED = "PROD_BLOCKED"
    DRIVER_MISSING = "DRIVER_MISSING"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class DbProfile(BaseModel):
    """项目级非敏感数据库环境配置（严禁存放明文密码，仅存 `secret_ref` 引用 ID）。"""

    profile_id: str
    label: str
    dialect: DbDialect = DbDialect.SQLITE
    env_tier: DbEnvTier = DbEnvTier.LOCAL
    host: str | None = None
    port: int | None = None
    database: str = ""
    secret_ref: str
    allowed_schemas: list[str] = Field(default_factory=list)
    default_mode: DbAccessMode = DbAccessMode.SCHEMA_ONLY
    max_mode: DbAccessMode = DbAccessMode.READONLY_ROWS
    max_rows: int = 50
    timeout_seconds: float = 5.0
    mask_columns: list[str] = Field(default_factory=lambda: list(DEFAULT_MASK_COLUMNS))
    confirmed_readonly: bool = False


class DbHealthResult(BaseModel):
    """无泄露连通性探测结果。"""

    ok: bool
    code: DbHealthCode
    message: str
    visible_tables: int | None = None
    latency_ms: int | None = None


class DbTableColumn(BaseModel):
    name: str
    data_type: str
    nullable: bool = True
    primary_key: bool = False
    default: str | None = None
    comment: str | None = None


class DbTableSchema(BaseModel):
    table_name: str
    columns: list[DbTableColumn] = Field(default_factory=list)


class DbQueryResult(BaseModel):
    ok: bool
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    masked_cells: int = 0
    truncated: bool = False
    error_code: str | None = None
    error: str | None = None


def db_mcp_tools_for_mode(mode: DbAccessMode) -> list[str]:
    """根据会话数据粒度返回允许暴露的 MCP 工具名列表。"""
    if mode == DbAccessMode.NONE:
        return []
    if mode == DbAccessMode.SCHEMA_ONLY:
        return list(DB_SCHEMA_MCP_TOOLS)
    return list(DB_ALL_MCP_TOOLS)
