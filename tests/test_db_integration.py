"""只读数据库凭证代理主链集成测试：向后兼容、Bash 防火墙、会话级提权隔离与端到端编译。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from autodeme.compiler.compiler import CompiledNodeRequest, NodeCompiler, PathGuard
from autodeme.db.connector import ReadOnlyDbClient
from autodeme.db.spec import (
    DB_ALL_MCP_TOOLS,
    DB_SCHEMA_MCP_TOOLS,
    DbAccessMode,
    DbDialect,
    DbEnvTier,
    DbHealthCode,
    DbProfile,
)
from autodeme.db.vault import SecretVault
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    FrozenSnapshot,
    NodeSpec,
    PlanIR,
    ProjectConfig,
    StageDefinition,
    StageMode,
    TaskRecord,
)
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput, check_bash_db_command
from autodeme.workflow.machine import OrchestratorService


def _init_sample_sqlite(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT)")
        conn.execute("INSERT INTO orders (status) VALUES ('OPEN')")
        conn.commit()
    finally:
        conn.close()


def test_legacy_models_without_db_fields_remain_compatible() -> None:
    proj = ProjectConfig.model_validate(
        {"project_id": "p1", "name": "legacy", "root_path": "/tmp/legacy"}
    )
    assert proj.db_profiles == []

    stage = StageDefinition.model_validate(
        {
            "id": "req",
            "name": "需求对齐",
            "mode": StageMode.INTERACTIVE_READONLY,
            "agent_id": "req-analyst",
        }
    )
    assert stage.enable_db is None

    node = NodeSpec.model_validate(
        {"id": "req", "role": "需求对齐", "agent_asset_id": "req-analyst"}
    )
    assert node.enable_db is None

    snap = FrozenSnapshot.model_validate(
        {"project_root": "/tmp/legacy", "plan": PlanIR().model_dump()}
    )
    assert snap.db_profile_id is None
    assert snap.db_access_mode == DbAccessMode.NONE
    assert snap.db_tools == []

    task = TaskRecord.model_validate(
        {
            "task_id": "t1",
            "project_id": "p1",
            "project_root": "/tmp/legacy",
            "title": "legacy task",
            "plan": PlanIR().model_dump(),
        }
    )
    assert task.db_profile_id is None
    assert task.db_access_mode == DbAccessMode.NONE


def test_bash_db_cli_and_env_firewall() -> None:
    for blocked in (
        "mysql -h 10.0.0.1 -u ro -p",
        "mysqldump mydb > dump.sql",
        "psql postgres://u:p@host/db",
        "pg_dump mydb",
        "mongosh",
        "redis-cli GET secret",
        "sqlplus sys/pwd@orcl",
        "sqlcmd -S localhost",
        "sqlite3 demo.db 'select * from t'",
        "cat .env",
        "grep DB_PASSWORD backend/.env.prod",
    ):
        ok, reason = check_bash_db_command(blocked)
        assert ok is False, f"expected blocked: {blocked}"
        assert reason

    for allowed in (
        "cat .env.example",
        "pytest tests/test_db_broker.py -v",
        "git status -sb",
        "echo hello world",
        "",
    ):
        ok, _ = check_bash_db_command(allowed)
        assert ok is True, f"expected allowed: {allowed}"


async def test_session_db_elevation_does_not_mutate_project_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    db_file = tmp_path / "dev.sqlite3"
    _init_sample_sqlite(db_file)

    vault = SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False)
    client = ReadOnlyDbClient(vault=vault)
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    recorded: list[CompiledNodeRequest] = []

    def _handler(req: CompiledNodeRequest, _guard: PathGuard) -> NodeRunOutput:
        recorded.append(req)
        return NodeRunOutput(ok=True, summary="已收到", final_text="已收到", session_id="s-1")

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(_handler),
        secret_vault=vault,
        db_client=client,
    )

    project = await service.register_project(name="demo", root_path=repo)
    profile = DbProfile(
        profile_id="dev-ro",
        label="开发只读库",
        dialect=DbDialect.SQLITE,
        env_tier=DbEnvTier.DEV,
        database=str(db_file),
        secret_ref="vault:demo:dev-ro",
        default_mode=DbAccessMode.SCHEMA_ONLY,
        max_mode=DbAccessMode.READONLY_ROWS,
        confirmed_readonly=True,
    )
    saved = await service.save_db_profile(
        project.project_id,
        profile,
        secret_payload='{"password":"super-secret-value-xyz"}',
    )
    assert len(saved.db_profiles) == 1

    # 密码绝不出现在账本持久化数据中
    raw_ledger = (tmp_path / "ledger.sqlite3").read_bytes()
    assert b"super-secret-value-xyz" not in raw_ledger

    # 宿主机健康探测成功
    health = await service.test_db_profile(project.project_id, "dev-ro")
    assert health.ok is True and health.code == DbHealthCode.OK and health.visible_tables == 1

    # 创建会话并先绑定 schema_only
    session = await service.create_session(project.project_id, title="DB 会话测试")
    session = await service.update_session_db_binding(
        session.task_id,
        profile_id="dev-ro",
        access_mode=DbAccessMode.SCHEMA_ONLY,
    )
    await service.run_stage_turn(session.task_id, "先看看表结构")
    req_schema = recorded[-1]
    assert req_schema.db_enabled is True
    assert req_schema.db_access_mode == DbAccessMode.SCHEMA_ONLY.value
    assert req_schema.db_tool_names == DB_SCHEMA_MCP_TOOLS
    assert "super-secret-value-xyz" not in req_schema.system_prompt

    # 会话内提权至 readonly_rows：仅影响当前会话，不反向修改项目默认配置
    session = await service.update_session_db_binding(
        session.task_id,
        profile_id="dev-ro",
        access_mode=DbAccessMode.READONLY_ROWS,
    )
    await service.run_stage_turn(session.task_id, "抽样查一下状态枚举")
    req_rows = recorded[-1]
    assert req_rows.db_enabled is True
    assert req_rows.db_access_mode == DbAccessMode.READONLY_ROWS.value
    assert req_rows.db_tool_names == DB_ALL_MCP_TOOLS
    assert "super-secret-value-xyz" not in req_rows.system_prompt

    reloaded_project = await service.get_project(project.project_id)
    assert reloaded_project.db_profiles[0].default_mode == DbAccessMode.SCHEMA_ONLY

    # 超过 max_mode 的提权必须拒绝
    schema_only_profile = DbProfile(
        profile_id="test-schema",
        label="仅结构测试库",
        dialect=DbDialect.SQLITE,
        env_tier=DbEnvTier.TEST,
        database=str(db_file),
        secret_ref="vault:demo:test-schema",
        default_mode=DbAccessMode.SCHEMA_ONLY,
        max_mode=DbAccessMode.SCHEMA_ONLY,
        confirmed_readonly=True,
    )
    await service.save_db_profile(project.project_id, schema_only_profile)
    with pytest.raises(ValueError, match="最高只允许"):
        await service.update_session_db_binding(
            session.task_id,
            profile_id="test-schema",
            access_mode=DbAccessMode.READONLY_ROWS,
        )

    # prod_blocked 硬拦截
    prod_profile = DbProfile(
        profile_id="prod",
        label="生产库",
        dialect=DbDialect.SQLITE,
        env_tier=DbEnvTier.PROD_BLOCKED,
        database=str(db_file),
        secret_ref="vault:demo:prod",
        confirmed_readonly=True,
    )
    await service.save_db_profile(project.project_id, prod_profile)
    with pytest.raises(ValueError, match="生产环境"):
        await service.update_session_db_binding(
            session.task_id,
            profile_id="prod",
            access_mode=DbAccessMode.SCHEMA_ONLY,
        )
