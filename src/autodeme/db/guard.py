"""只读 SQL AST 校验器（基于 sqlglot）、敏感列脱敏与零泄露错误码归类。"""

from __future__ import annotations

import re
from typing import Any

import sqlglot
from sqlglot import exp

from autodeme.db.spec import DEFAULT_MASK_COLUMNS, DbDialect, DbHealthCode

HARD_MAX_ROWS = 200

_SQLGLOT_DIALECT_MAP: dict[DbDialect, str] = {
    DbDialect.SQLITE: "sqlite",
    DbDialect.MYSQL: "mysql",
    DbDialect.POSTGRES: "postgres",
}

_ALLOWED_ROOT_TYPES = (exp.Select, exp.Union, exp.Subquery)

_FORBIDDEN_NODE_TYPES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Drop,
    exp.Create,
    exp.Alter,
    exp.Command,
    exp.Grant,
    exp.Merge,
    exp.TruncateTable,
)

_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|jdbc:[a-z0-9]+)://[^\s]+"
)


class SqlGuardError(ValueError):
    """SQL 安全校验未通过。"""


def validate_readonly_sql(
    sql: str,
    *,
    dialect: DbDialect = DbDialect.SQLITE,
    max_rows: int = 50,
) -> str:
    """使用 sqlglot AST 严格校验单条只读查询并强制注入/收紧 LIMIT。"""
    cleaned = (sql or "").strip()
    if not cleaned:
        raise SqlGuardError("SQL 不能为空")

    effective_limit = max(1, min(int(max_rows), HARD_MAX_ROWS))
    sg_dialect = _SQLGLOT_DIALECT_MAP.get(dialect, "sqlite")
    try:
        statements = [s for s in sqlglot.parse(cleaned, read=sg_dialect) if s is not None]
    except Exception as exc:
        raise SqlGuardError(f"SQL 语法解析失败: {exc}") from exc

    if len(statements) != 1:
        raise SqlGuardError("仅允许执行单条只读 SELECT 查询（禁止多语句分号注入）")

    stmt = statements[0]
    if not isinstance(stmt, _ALLOWED_ROOT_TYPES):
        raise SqlGuardError(f"只读网关拒绝非查询语句类型: {type(stmt).__name__}")

    for forbidden in _FORBIDDEN_NODE_TYPES:
        if stmt.find(forbidden) is not None:
            raise SqlGuardError(f"只读网关检测到禁止的子句/语句: {forbidden.__name__}")

    # 强制注入或收紧外层 LIMIT
    existing_limit = stmt.args.get("limit")
    if existing_limit is None:
        stmt = stmt.limit(effective_limit)
    elif isinstance(existing_limit, exp.Limit) and isinstance(
        existing_limit.expression, exp.Literal
    ):
        try:
            asked = int(existing_limit.expression.this)
            if asked > effective_limit:
                stmt = stmt.limit(effective_limit)
        except (TypeError, ValueError):
            stmt = stmt.limit(effective_limit)
    else:
        stmt = stmt.limit(effective_limit)

    return stmt.sql(dialect=sg_dialect)


def mask_rows(
    columns: list[str],
    rows: list[dict[str, Any]],
    *,
    mask_columns: list[str] | tuple[str, ...] = DEFAULT_MASK_COLUMNS,
) -> tuple[list[dict[str, Any]], int]:
    """按敏感列名关键词与连接串值模式自动脱敏，防止 PII/凭证回流上下文。"""
    patterns = [p.lower() for p in mask_columns if p]
    masked_col_set = {col for col in columns if any(pat in col.lower() for pat in patterns)}
    masked_count = 0
    safe_rows: list[dict[str, Any]] = []
    for row in rows:
        new_row: dict[str, Any] = {}
        for col in columns:
            val = row.get(col)
            if val is not None and col in masked_col_set:
                new_row[col] = "[REDACTED]"
                masked_count += 1
            elif isinstance(val, str) and _SENSITIVE_VALUE_RE.search(val):
                new_row[col] = "[REDACTED_URI]"
                masked_count += 1
            else:
                new_row[col] = val
        safe_rows.append(new_row)
    return safe_rows, masked_count


def bucket_db_error(exc: Exception) -> tuple[DbHealthCode, str]:
    """将数据库驱动原生异常映射为固定安全枚举与脱敏中文提示（绝不透传 IP/密码/DSN）。"""
    msg = str(exc).lower()
    if any(
        k in msg for k in ("access denied", "auth", "password", "authentication failed", "1045")
    ):
        return (
            DbHealthCode.AUTH_FAILED,
            "鉴权失败，请用户在项目「数据库环境」配置中检查只读账号密码",
        )
    if any(
        k in msg
        for k in ("refused", "timed out", "timeout", "unreachable", "name or service", "nodename")
    ):
        return (
            DbHealthCode.NETWORK_UNREACHABLE,
            "数据库不可达或连接超时，请确认 VPN / 内网 / 本地容器状态",
        )
    if any(k in msg for k in ("permission denied", "select command denied", "1142")):
        return (
            DbHealthCode.PERMISSION_DENIED,
            "只读账号缺少所需库表的元数据或 SELECT 读取权限",
        )
    if isinstance(exc, ModuleNotFoundError):
        return (
            DbHealthCode.DRIVER_MISSING,
            "缺少对应数据库驱动包，请按需安装（SQLite 为内置零依赖）",
        )
    return (
        DbHealthCode.INTERNAL_ERROR,
        "数据库连接或查询异常（详情已仅记录在宿主机本地日志）",
    )
