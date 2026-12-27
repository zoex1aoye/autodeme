"""autodeme 只读数据库凭证代理底座（keyring/vault.enc + sqlglot AST + 脱敏 + MCP）。"""

from autodeme.db.connector import ReadOnlyDbClient
from autodeme.db.guard import SqlGuardError, bucket_db_error, mask_rows, validate_readonly_sql
from autodeme.db.spec import (
    DB_ALL_MCP_TOOLS,
    DB_MCP_SERVER_NAME,
    DB_SCHEMA_MCP_TOOLS,
    DEFAULT_MASK_COLUMNS,
    TOOL_DB_DESCRIBE_TABLE,
    TOOL_DB_HEALTH_CHECK,
    TOOL_DB_LIST_TABLES,
    TOOL_DB_QUERY_READONLY,
    DbAccessMode,
    DbDialect,
    DbEnvTier,
    DbHealthCode,
    DbHealthResult,
    DbProfile,
    DbQueryResult,
    DbTableColumn,
    DbTableSchema,
    db_mcp_tools_for_mode,
)
from autodeme.db.vault import SecretVault, SecretVaultError

__all__ = [
    "DB_ALL_MCP_TOOLS",
    "DB_MCP_SERVER_NAME",
    "DB_SCHEMA_MCP_TOOLS",
    "DEFAULT_MASK_COLUMNS",
    "TOOL_DB_DESCRIBE_TABLE",
    "TOOL_DB_HEALTH_CHECK",
    "TOOL_DB_LIST_TABLES",
    "TOOL_DB_QUERY_READONLY",
    "DbAccessMode",
    "DbDialect",
    "DbEnvTier",
    "DbHealthCode",
    "DbHealthResult",
    "DbProfile",
    "DbQueryResult",
    "DbTableColumn",
    "DbTableSchema",
    "ReadOnlyDbClient",
    "SecretVault",
    "SecretVaultError",
    "SqlGuardError",
    "bucket_db_error",
    "db_mcp_tools_for_mode",
    "mask_rows",
    "validate_readonly_sql",
]
