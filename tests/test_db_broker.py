"""只读数据库凭证代理核心测试：vault.enc、sqlglot AST、脱敏、零泄露探测与模式裁剪。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from autodeme.db.connector import ReadOnlyDbClient
from autodeme.db.guard import SqlGuardError, bucket_db_error, mask_rows, validate_readonly_sql
from autodeme.db.mcp_tools import build_db_tool_handlers
from autodeme.db.spec import DbAccessMode, DbDialect, DbEnvTier, DbHealthCode, DbProfile
from autodeme.db.vault import SecretVault, SecretVaultError


def _create_sample_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE sample_records ("
        "id INTEGER PRIMARY KEY, result_type TEXT NOT NULL, "
        "owner_phone TEXT, api_token TEXT)"
    )
    conn.executemany(
        "INSERT INTO sample_records (result_type, owner_phone, api_token) VALUES (?, ?, ?)",
        [
            ("3", "13800138000", "tok-secret-12345"),
            ("0", "13900139000", "tok-secret-67890"),
            ("2", None, "tok-secret-99999"),
        ],
    )
    conn.commit()
    conn.close()


def test_secret_vault_fernet_roundtrip_and_env_ref(tmp_path: Path, monkeypatch) -> None:
    vault = SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False)
    ref = vault.store_secret("vault:p1:dev", '{"username":"ro","password":"s3cr3t!"}')
    assert ref == "vault:p1:dev"
    assert vault.vault_file.is_file()
    # 磁盘密文绝不包含明文密码
    assert b"s3cr3t!" not in vault.vault_file.read_bytes()
    assert "s3cr3t!" in (vault.resolve_secret("vault:p1:dev") or "")

    # 删除凭证
    vault.delete_secret("vault:p1:dev")
    assert vault.resolve_secret("vault:p1:dev") is None

    # env: 引用读取与禁写保护
    monkeypatch.setenv("AUTODEME_TEST_DB", "ro-pass")
    assert vault.resolve_secret("env:AUTODEME_TEST_DB") == "ro-pass"
    with pytest.raises(SecretVaultError):
        vault.store_secret("env:AUTODEME_TEST_DB", "overwrite")


def test_sql_guard_blocks_mutations_and_injects_limit() -> None:
    safe = validate_readonly_sql("SELECT id, result_type FROM sample_records", max_rows=20)
    assert "LIMIT 20" in safe.upper()

    capped = validate_readonly_sql("SELECT * FROM sample_records LIMIT 9999", max_rows=50)
    assert "LIMIT 50" in capped.upper()

    for bad in (
        "SELECT 1; DROP TABLE sample_records;",
        "DELETE FROM sample_records",
        "UPDATE sample_records SET result_type = '1'",
        "INSERT INTO sample_records VALUES (1, '2', '3', '4')",
        "ALTER TABLE sample_records ADD COLUMN x TEXT",
        "",
    ):
        with pytest.raises(SqlGuardError):
            validate_readonly_sql(bad, dialect=DbDialect.SQLITE)


def test_mask_rows_and_error_bucketing_never_leak_secrets() -> None:
    rows, count = mask_rows(
        ["id", "owner_phone", "note"],
        [
            {
                "id": 1,
                "owner_phone": "13800138000",
                "note": "postgres://admin:pwd@10.0.0.9/prod",
            }
        ],
    )
    assert count == 2
    assert rows[0]["owner_phone"] == "[REDACTED]"
    assert rows[0]["note"] == "[REDACTED_URI]"

    code, msg = bucket_db_error(RuntimeError("Access denied for user 'ro'@'10.1.2.3' (password)"))
    assert code == DbHealthCode.AUTH_FAILED
    assert "10.1.2.3" not in msg
    assert "ro" not in msg

    code2, msg2 = bucket_db_error(RuntimeError("Connection refused to 192.168.1.99:3306"))
    assert code2 == DbHealthCode.NETWORK_UNREACHABLE
    assert "192.168.1.99" not in msg2
    assert "3306" not in msg2


async def test_db_mcp_tools_mode_cropping_and_sqlite_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "demo.sqlite3"
    _create_sample_sqlite(db_file)

    vault = SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False)
    client = ReadOnlyDbClient(vault=vault)
    profile = DbProfile(
        profile_id="local",
        label="本地 SQLite 测试库",
        dialect=DbDialect.SQLITE,
        env_tier=DbEnvTier.LOCAL,
        database=str(db_file),
        secret_ref="vault:demo:local",
        max_rows=2,
        confirmed_readonly=True,
    )

    # 1. schema_only 物理裁剪掉 db_query_readonly
    schema_handlers: dict[str, Any] = {
        h._tool_definition.name: h
        for h in build_db_tool_handlers(client, profile, DbAccessMode.SCHEMA_ONLY)
    }
    assert "db_health_check" in schema_handlers
    assert "db_list_tables" in schema_handlers
    assert "db_describe_table" in schema_handlers
    assert "db_query_readonly" not in schema_handlers

    health = json.loads((await schema_handlers["db_health_check"]({}))["content"][0]["text"])
    assert health["ok"] is True and health["visible_tables"] == 1

    tables = json.loads((await schema_handlers["db_list_tables"]({}))["content"][0]["text"])
    assert tables["tables"] == ["sample_records"]

    desc = json.loads(
        (await schema_handlers["db_describe_table"]({"table_name": "sample_records"}))["content"][
            0
        ]["text"]
    )
    assert any(c["name"] == "result_type" for c in desc["columns"])

    # 2. readonly_rows 放开受限 SELECT，并验证自动 LIMIT + 敏感列脱敏
    row_handlers: dict[str, Any] = {
        h._tool_definition.name: h
        for h in build_db_tool_handlers(client, profile, DbAccessMode.READONLY_ROWS)
    }
    assert "db_query_readonly" in row_handlers

    q_out = json.loads(
        (
            await row_handlers["db_query_readonly"](
                {"sql": "SELECT id, result_type, owner_phone, api_token FROM sample_records"}
            )
        )["content"][0]["text"]
    )
    assert q_out["ok"] is True
    assert q_out["row_count"] == 2  # max_rows=2 生效
    assert q_out["masked_cells"] == 4  # 2 行 * (owner_phone + api_token)
    assert all(r["owner_phone"] == "[REDACTED]" for r in q_out["rows"])
    assert all(r["api_token"] == "[REDACTED]" for r in q_out["rows"])

    # 3. prod_blocked 硬拦截
    prod_profile = profile.model_copy(update={"env_tier": DbEnvTier.PROD_BLOCKED})
    prod_health = client.health_check(prod_profile)
    assert prod_health.ok is False and prod_health.code == DbHealthCode.PROD_BLOCKED
