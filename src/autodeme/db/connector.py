"""只读数据库驱动适配层：内置零依赖 SQLite（mode=ro），按需动态加载 PyMySQL / psycopg。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from autodeme.db.guard import SqlGuardError, bucket_db_error, mask_rows, validate_readonly_sql
from autodeme.db.spec import (
    DbDialect,
    DbEnvTier,
    DbHealthCode,
    DbHealthResult,
    DbProfile,
    DbQueryResult,
    DbTableColumn,
    DbTableSchema,
)
from autodeme.db.vault import SecretVault


def _parse_secret_json(raw: str) -> tuple[str | None, str | None, str | None]:
    """支持 JSON `{username, password, dsn}` 或纯字符串（DSN/密码）。"""
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return (
                    str(obj.get("username") or "") or None,
                    str(obj.get("password") or "") or None,
                    str(obj.get("dsn") or "") or None,
                )
        except json.JSONDecodeError:
            pass
    if "://" in stripped:
        return None, None, stripped
    return None, stripped, None


def _build_sqlite_ro_uri(profile: DbProfile, secret_raw: str | None) -> str:
    db_path = profile.database.strip()
    if not db_path and secret_raw:
        _, _, dsn = _parse_secret_json(secret_raw)
        db_path = dsn or secret_raw.strip()
    resolved = Path(db_path).expanduser().resolve(strict=False)
    return f"file:{quote_plus(str(resolved), safe='/')}?mode=ro"


class ReadOnlyDbClient:
    """宿主机进程内只读数据库代理：凭证仅在方法内短生命期内存解密使用。"""

    def __init__(self, vault: SecretVault | None = None) -> None:
        self.vault = vault or SecretVault()

    def _validate_profile(self, profile: DbProfile) -> DbHealthResult | None:
        if profile.env_tier == DbEnvTier.PROD_BLOCKED:
            return DbHealthResult(
                ok=False,
                code=DbHealthCode.PROD_BLOCKED,
                message="生产环境已硬性禁止接入代理",
            )
        if not profile.confirmed_readonly:
            return DbHealthResult(
                ok=False,
                code=DbHealthCode.PERMISSION_DENIED,
                message="请在项目配置中勾选确认该环境为只读账号",
            )
        if profile.dialect != DbDialect.SQLITE:
            secret = self.vault.resolve_secret(profile.secret_ref)
            if not secret:
                return DbHealthResult(
                    ok=False,
                    code=DbHealthCode.CONFIG_MISSING,
                    message="未在本地凭证库中找到该环境的凭证，请用户在配置弹窗重新保存",
                )
        return None

    def _connect_sqlite(self, profile: DbProfile) -> sqlite3.Connection:
        secret = self.vault.resolve_secret(profile.secret_ref)
        uri = _build_sqlite_ro_uri(profile, secret)
        conn = sqlite3.connect(uri, uri=True, timeout=profile.timeout_seconds)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        return conn

    def _connect_mysql(self, profile: DbProfile) -> Any:
        import pymysql  # type: ignore[import-untyped]

        secret = self.vault.resolve_secret(profile.secret_ref) or ""
        username, password, _dsn = _parse_secret_json(secret)
        conn = pymysql.connect(
            host=profile.host or "127.0.0.1",
            port=profile.port or 3306,
            user=username or "",
            password=password or "",
            database=profile.database or None,
            connect_timeout=int(max(1, profile.timeout_seconds)),
            read_timeout=int(max(1, profile.timeout_seconds)),
            cursorclass=pymysql.cursors.DictCursor,
        )
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
        return conn

    def _connect_postgres(self, profile: DbProfile) -> Any:
        import psycopg  # type: ignore[import-untyped]

        secret = self.vault.resolve_secret(profile.secret_ref) or ""
        username, password, dsn = _parse_secret_json(secret)
        if dsn:
            conn = psycopg.connect(dsn, connect_timeout=int(max(1, profile.timeout_seconds)))
        else:
            conn = psycopg.connect(
                host=profile.host or "127.0.0.1",
                port=profile.port or 5432,
                user=username or "",
                password=password or "",
                dbname=profile.database or None,
                connect_timeout=int(max(1, profile.timeout_seconds)),
            )
        conn.read_only = True
        return conn

    def _list_tables_sync(self, profile: DbProfile) -> list[str]:
        if profile.dialect == DbDialect.SQLITE:
            conn = self._connect_sqlite(profile)
            try:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
                return [str(r[0]) for r in rows]
            finally:
                conn.close()
        if profile.dialect == DbDialect.MYSQL:
            conn = self._connect_mysql(profile)
            try:
                with conn.cursor() as cur:
                    if profile.allowed_schemas:
                        placeholders = ",".join(["%s"] * len(profile.allowed_schemas))
                        cur.execute(
                            "SELECT TABLE_NAME FROM information_schema.TABLES "
                            f"WHERE TABLE_SCHEMA IN ({placeholders}) ORDER BY TABLE_NAME",
                            tuple(profile.allowed_schemas),
                        )
                    else:
                        cur.execute(
                            "SELECT TABLE_NAME FROM information_schema.TABLES "
                            "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME"
                        )
                    return [str(r["TABLE_NAME"]) for r in cur.fetchall()]
            finally:
                conn.close()
        conn = self._connect_postgres(profile)
        try:
            with conn.cursor() as cur:
                schemas = profile.allowed_schemas or ["public"]
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = ANY(%s) ORDER BY table_name",
                    (schemas,),
                )
                return [str(r[0]) for r in cur.fetchall()]
        finally:
            conn.close()

    def health_check(self, profile: DbProfile) -> DbHealthResult:
        """无泄露连通性探测：仅返回固定枚举、表数量与耗时。"""
        err = self._validate_profile(profile)
        if err is not None:
            return err
        t0 = time.monotonic()
        try:
            tables = self._list_tables_sync(profile)
            latency = int((time.monotonic() - t0) * 1000)
            return DbHealthResult(
                ok=True,
                code=DbHealthCode.OK,
                message="连通正常",
                visible_tables=len(tables),
                latency_ms=latency,
            )
        except Exception as exc:
            code, msg = bucket_db_error(exc)
            return DbHealthResult(ok=False, code=code, message=msg)

    def list_tables(self, profile: DbProfile) -> tuple[bool, list[str], str | None]:
        err = self._validate_profile(profile)
        if err is not None:
            return False, [], err.message
        try:
            return True, self._list_tables_sync(profile), None
        except Exception as exc:
            _, msg = bucket_db_error(exc)
            return False, [], msg

    def describe_table(
        self, profile: DbProfile, table_name: str
    ) -> tuple[bool, DbTableSchema | None, str | None]:
        err = self._validate_profile(profile)
        if err is not None:
            return False, None, err.message
        safe_table = (table_name or "").strip()
        if not safe_table or not all(c.isalnum() or c in "._" for c in safe_table):
            return False, None, "非法表名"
        try:
            if profile.dialect == DbDialect.SQLITE:
                conn = self._connect_sqlite(profile)
                try:
                    rows = conn.execute(f'PRAGMA table_info("{safe_table}")').fetchall()
                    cols = [
                        DbTableColumn(
                            name=str(r["name"]),
                            data_type=str(r["type"] or ""),
                            nullable=not bool(r["notnull"]),
                            primary_key=bool(r["pk"]),
                            default=str(r["dflt_value"]) if r["dflt_value"] is not None else None,
                        )
                        for r in rows
                    ]
                    return True, DbTableSchema(table_name=safe_table, columns=cols), None
                finally:
                    conn.close()
            if profile.dialect == DbDialect.MYSQL:
                conn = self._connect_mysql(profile)
                try:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, "
                            "COLUMN_DEFAULT, COLUMN_COMMENT FROM information_schema.COLUMNS "
                            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s "
                            "ORDER BY ORDINAL_POSITION",
                            (safe_table,),
                        )
                        cols = [
                            DbTableColumn(
                                name=str(r["COLUMN_NAME"]),
                                data_type=str(r["COLUMN_TYPE"]),
                                nullable=str(r["IS_NULLABLE"]).upper() == "YES",
                                primary_key=str(r["COLUMN_KEY"]).upper() == "PRI",
                                default=(
                                    str(r["COLUMN_DEFAULT"])
                                    if r["COLUMN_DEFAULT"] is not None
                                    else None
                                ),
                                comment=str(r["COLUMN_COMMENT"] or "") or None,
                            )
                            for r in cur.fetchall()
                        ]
                        return True, DbTableSchema(table_name=safe_table, columns=cols), None
                finally:
                    conn.close()
            conn = self._connect_postgres(profile)
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT column_name, data_type, is_nullable, column_default "
                        "FROM information_schema.columns WHERE table_name = %s "
                        "ORDER BY ordinal_position",
                        (safe_table,),
                    )
                    cols = [
                        DbTableColumn(
                            name=str(r[0]),
                            data_type=str(r[1]),
                            nullable=str(r[2]).upper() == "YES",
                            default=str(r[3]) if r[3] is not None else None,
                        )
                        for r in cur.fetchall()
                    ]
                    return True, DbTableSchema(table_name=safe_table, columns=cols), None
            finally:
                conn.close()
        except Exception as exc:
            _, msg = bucket_db_error(exc)
            return False, None, msg

    def query_readonly(self, profile: DbProfile, sql: str) -> DbQueryResult:
        err = self._validate_profile(profile)
        if err is not None:
            return DbQueryResult(ok=False, error_code=err.code.value, error=err.message)
        try:
            safe_sql = validate_readonly_sql(
                sql, dialect=profile.dialect, max_rows=profile.max_rows
            )
        except SqlGuardError as exc:
            return DbQueryResult(ok=False, error_code="SQL_REJECTED", error=str(exc))

        try:
            if profile.dialect == DbDialect.SQLITE:
                conn = self._connect_sqlite(profile)
                try:
                    cur = conn.execute(safe_sql)
                    raw_rows = cur.fetchmany(profile.max_rows + 1)
                    truncated = len(raw_rows) > profile.max_rows
                    raw_rows = raw_rows[: profile.max_rows]
                    cols = [d[0] for d in (cur.description or [])]
                    dict_rows = [{c: r[c] for c in cols} for r in raw_rows]
                finally:
                    conn.close()
            elif profile.dialect == DbDialect.MYSQL:
                conn = self._connect_mysql(profile)
                try:
                    with conn.cursor() as cur:
                        cur.execute(safe_sql)
                        raw_rows = list(cur.fetchmany(profile.max_rows + 1))
                        truncated = len(raw_rows) > profile.max_rows
                        dict_rows = raw_rows[: profile.max_rows]
                        cols = [d[0] for d in (cur.description or [])]
                finally:
                    conn.close()
            else:
                conn = self._connect_postgres(profile)
                try:
                    with conn.cursor() as cur:
                        cur.execute(safe_sql)
                        fetched = cur.fetchmany(profile.max_rows + 1)
                        truncated = len(fetched) > profile.max_rows
                        fetched = fetched[: profile.max_rows]
                        cols = [d[0] for d in (cur.description or [])]
                        dict_rows = [dict(zip(cols, r, strict=False)) for r in fetched]
                finally:
                    conn.close()
        except Exception as exc:
            code, msg = bucket_db_error(exc)
            return DbQueryResult(ok=False, error_code=code.value, error=msg)

        masked_rows, masked_cells = mask_rows(cols, dict_rows, mask_columns=profile.mask_columns)
        return DbQueryResult(
            ok=True,
            columns=cols,
            rows=masked_rows,
            row_count=len(masked_rows),
            masked_cells=masked_cells,
            truncated=truncated,
        )
