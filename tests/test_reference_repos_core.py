"""Ticket R1 核心测试：ReferenceRepo、GlobalLspBudget、账本持久化、LRU 淘汰与 MCP alias 路由。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from pydantic import ValidationError

from autodeme.compiler.compiler import PathGuard
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    FrozenSnapshot,
    GlobalLspBudget,
    PlanIR,
    ProjectConfig,
    ReferenceRepo,
    TaskRecord,
)
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.mcp_tools import build_lsp_tool_handlers
from autodeme.semantic.spec import (
    LSP_MCP_TOOL_NAMES,
    LspConfig,
    LspServerSpec,
    SemanticLocation,
    SemanticQueryResult,
    SemanticSymbol,
)


class _FakeLspClient:
    def __init__(self, spec: LspServerSpec, workspace_root: Path, timeout_seconds: float) -> None:
        self.spec = spec
        self.workspace_root = workspace_root
        self.timeout_seconds = timeout_seconds
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def find_symbol(
        self, query: str, file_path: str | Path | None = None
    ) -> SemanticQueryResult:
        loc_file = str(file_path or (self.workspace_root / "src" / "Main.java"))
        return SemanticQueryResult(
            ok=True,
            operation="find_symbol",
            server_id=self.spec.server_id,
            symbols=[
                SemanticSymbol(
                    name=f"{query}@{self.workspace_root.name}",
                    kind="Class",
                    location=SemanticLocation(file_path=loc_file, line=1, character=1),
                )
            ],
        )

    async def definition(
        self, file_path: str | Path, line: int, character: int
    ) -> SemanticQueryResult:
        return SemanticQueryResult(
            ok=True,
            operation="definition",
            server_id=self.spec.server_id,
            locations=[SemanticLocation(file_path=str(file_path), line=line, character=character)],
        )

    async def references(
        self,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        include_declaration: bool = False,
    ) -> SemanticQueryResult:
        return SemanticQueryResult(
            ok=True,
            operation="references",
            server_id=self.spec.server_id,
            locations=[SemanticLocation(file_path=str(file_path), line=line, character=character)],
        )

    async def diagnostics(self, file_path: str | Path | None = None) -> SemanticQueryResult:
        return SemanticQueryResult(ok=True, operation="diagnostics", server_id=self.spec.server_id)


def _dummy_lsp_config(tmp_path: Path, *, max_clients: int = 4) -> LspConfig:
    fake_java = tmp_path / "_fake_java"
    fake_jdtls = tmp_path / "_fake_jdtls"
    if not fake_java.exists():
        fake_java.write_text("", encoding="utf-8")
    if not fake_jdtls.exists():
        fake_jdtls.write_text("", encoding="utf-8")
    return LspConfig(
        enabled=True,
        max_clients=max_clients,
        java_home=str(fake_java),
        jdtls_home=str(fake_jdtls),
    )


def _tool_map(handlers: list[Any]) -> dict[str, Any]:
    return {h._tool_definition.name: h for h in handlers}


def _decode_tool_result(res: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    text = res["content"][0]["text"]
    return json.loads(text), bool(res.get("isError", False))


def test_reference_repo_readonly_and_budget_models(tmp_path: Path) -> None:
    repo = ReferenceRepo(
        id="ref-1",
        alias="v1-be",
        root_path=str(tmp_path / "v1-be"),
        purpose="legacy backend reference",
        enable_lsp=True,
    )
    assert repo.read_only is True

    with pytest.raises(ValidationError):
        ReferenceRepo(
            id="ref-bad",
            alias="bad",
            root_path=str(tmp_path / "bad"),
            read_only=False,  # type: ignore[arg-type]
        )

    cfg = ProjectConfig(
        project_id="p1",
        name="demo",
        root_path=str(tmp_path),
        reference_repos=[repo],
    )
    assert cfg.reference_repos[0].alias == "v1-be"

    snap = FrozenSnapshot(
        project_root=str(tmp_path),
        plan=PlanIR(),
        reference_repos=[repo],
    )
    assert snap.reference_repos[0].id == "ref-1"

    assert GlobalLspBudget().effective_max_clients() == 3
    assert GlobalLspBudget(max_clients=2, total_memory_mb=6144).effective_max_clients() == 2
    assert GlobalLspBudget(max_clients=5, total_memory_mb=0).effective_max_clients() == 5
    assert GlobalLspBudget(max_clients=4, total_memory_mb=512).effective_max_clients() == 1
    assert GlobalLspBudget(max_clients=0, total_memory_mb=4096).effective_max_clients() == 1


@pytest.mark.asyncio
async def test_ledger_persists_mounted_refs_and_global_lsp_budget(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.sqlite3"
    store = LedgerStore(db_path)
    await store.init()

    # GlobalLspBudget 默认值与持久化往返
    default_budget = await store.get_global_lsp_budget()
    assert default_budget == GlobalLspBudget()
    custom = GlobalLspBudget(
        max_clients=6,
        total_memory_mb=8192,
        per_jdtls_mb=2048,
        per_vtsls_mb=512,
        idle_ttl_seconds=120.0,
    )
    await store.save_global_lsp_budget(custom)
    loaded_budget = await store.get_global_lsp_budget()
    assert loaded_budget == custom

    # TaskRecord.mounted_ref_repo_ids 持久化与更新
    task = TaskRecord(
        task_id="t-1",
        project_id="p-1",
        project_root=str(tmp_path),
        title="cross repo",
        plan=PlanIR(),
        mounted_ref_repo_ids=["ref-1"],
    )
    await store.create_task(task)
    fetched = await store.get_task("t-1")
    assert fetched is not None
    assert fetched.mounted_ref_repo_ids == ["ref-1"]

    updated = await store.update_task("t-1", mounted_ref_repo_ids=["ref-1", "ref-2"])
    assert updated.mounted_ref_repo_ids == ["ref-1", "ref-2"]

    # 验证旧表缺少 mounted_ref_repo_ids_json 列时可平滑迁移
    legacy_db = tmp_path / "legacy.sqlite3"
    async with aiosqlite.connect(legacy_db) as db:
        await db.execute(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL DEFAULT '',
                project_root TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                stages_json TEXT NOT NULL DEFAULT '[]',
                current_stage_index INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                branch_name TEXT,
                backup_dir TEXT,
                plan_json TEXT NOT NULL,
                snapshot_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.commit()
    legacy_store = LedgerStore(legacy_db)
    await legacy_store.init()
    async with aiosqlite.connect(legacy_db) as db:
        async with db.execute("PRAGMA table_info(tasks)") as cur:
            cols = {row[1] for row in await cur.fetchall()}
    assert "mounted_ref_repo_ids_json" in cols


@pytest.mark.asyncio
async def test_lsp_manager_evicts_low_priority_before_active(tmp_path: Path) -> None:
    created: dict[str, _FakeLspClient] = {}

    def factory(spec: LspServerSpec, root: Path, timeout: float) -> _FakeLspClient:
        client = _FakeLspClient(spec, root, timeout)
        created[root.name] = client
        return client

    active_a = tmp_path / "active-a"
    ref_b = tmp_path / "ref-b"
    active_c = tmp_path / "active-c"
    for d in (active_a, ref_b, active_c):
        d.mkdir()
        (d / "pom.xml").write_text("<project/>", encoding="utf-8")

    manager = LspClientManager(client_factory=factory, max_clients=4, cache_root=tmp_path / "cache")
    manager.apply_budget(max_clients=2, idle_ttl_seconds=300.0)
    cfg = _dummy_lsp_config(tmp_path, max_clients=4)

    # 先启动 active_a（高优，最旧），再启动 ref_b（低优，较新）
    c1, err1 = await manager.get_or_start_client("p1", active_a, cfg, low_priority=False)
    assert c1 is not None and err1 is None
    c2, err2 = await manager.get_or_start_client("p1", ref_b, cfg, low_priority=True)
    assert c2 is not None and err2 is None

    snap = manager.status_snapshot()
    assert snap == {"active_count": 2, "max_clients": 2, "low_priority_count": 1}

    # 再启动 active_c 时容量已满，应优先淘汰低优 ref_b，保留更旧的 active_a
    c3, err3 = await manager.get_or_start_client("p1", active_c, cfg, low_priority=False)
    assert c3 is not None and err3 is None
    assert created["ref-b"].stopped is True
    assert created["active-a"].stopped is False
    assert created["active-c"].stopped is False
    assert manager.status_snapshot() == {
        "active_count": 2,
        "max_clients": 2,
        "low_priority_count": 0,
    }


@pytest.mark.asyncio
async def test_lsp_mcp_tools_route_repo_alias_and_guard_reads(tmp_path: Path) -> None:
    active_root = tmp_path / "active"
    ref_root = tmp_path / "v1-be"
    outside_root = tmp_path / "outside"
    for d in (active_root / "src", ref_root / "src", outside_root):
        d.mkdir(parents=True)
    (active_root / "pom.xml").write_text("<project/>", encoding="utf-8")
    (ref_root / "pom.xml").write_text("<project/>", encoding="utf-8")
    (ref_root / "src" / "Service.java").write_text("class Service {}\n", encoding="utf-8")
    (ref_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (outside_root / "secret.java").write_text("class Secret {}\n", encoding="utf-8")

    created: dict[str, _FakeLspClient] = {}

    def factory(spec: LspServerSpec, root: Path, timeout: float) -> _FakeLspClient:
        client = _FakeLspClient(spec, root, timeout)
        created[root.name] = client
        return client

    manager = LspClientManager(client_factory=factory, max_clients=4, cache_root=tmp_path / "cache")
    cfg = _dummy_lsp_config(tmp_path)
    guard = PathGuard(active_root, allowed_read_roots=[ref_root])
    handlers = build_lsp_tool_handlers(
        manager,
        "p1",
        active_root,
        cfg,
        guard,
        reference_repos={"v1-be": (ref_root, cfg)},
    )
    tools = _tool_map(handlers)
    assert len(LSP_MCP_TOOL_NAMES) == 5

    # 省略 repo：路由到当前工作区，低优先级计数为 0
    payload, is_err = _decode_tool_result(await tools["lsp_find_symbol"]({"query": "Order"}))
    assert not is_err
    assert payload["symbols"][0]["name"] == "Order@active"
    assert manager.status_snapshot()["low_priority_count"] == 0

    # 指定 repo="v1-be"：路由到参考仓库，且标记为 low_priority=True
    payload_ref, is_err_ref = _decode_tool_result(
        await tools["lsp_find_symbol"](
            {"query": "Service", "file_path": "src/Service.java", "repo": "v1-be"}
        )
    )
    assert not is_err_ref
    assert payload_ref["symbols"][0]["name"] == "Service@v1-be"
    assert manager.status_snapshot()["low_priority_count"] == 1

    # 未知 repo 别名：返回错误
    err_payload, is_err_unknown = _decode_tool_result(
        await tools["lsp_find_symbol"]({"query": "X", "repo": "nope"})
    )
    assert is_err_unknown is True
    assert "nope" in err_payload["error"]

    # PathGuard 拦截参考仓库内的敏感文件与越界路径
    env_payload, is_err_env = _decode_tool_result(
        await tools["lsp_definition"](
            {"file_path": ".env", "line": 1, "character": 1, "repo": "v1-be"}
        )
    )
    assert is_err_env is True
    assert "敏感" in env_payload["error"]

    out_payload, is_err_out = _decode_tool_result(
        await tools["lsp_references"](
            {
                "file_path": str(outside_root / "secret.java"),
                "line": 1,
                "character": 1,
                "repo": "v1-be",
            }
        )
    )
    assert is_err_out is True
    assert "越界" in out_payload["error"]

    # 诊断与刷新也支持 repo 路由与未知别名拦截
    diag_payload, is_err_diag = _decode_tool_result(
        await tools["lsp_diagnostics"]({"repo": "v1-be"})
    )
    assert not is_err_diag
    assert diag_payload["ok"] is True

    ref_payload, is_err_refresh = _decode_tool_result(
        await tools["lsp_refresh"]({"repo": "v1-be", "restart": False})
    )
    assert not is_err_refresh
    assert ref_payload["stopped_servers"] == ["jdtls"]
    assert created["v1-be"].stopped is True

    # 未挂载到 PathGuard 的参考仓库路径会被拒绝
    strict_guard = PathGuard(active_root)
    strict_tools = _tool_map(
        build_lsp_tool_handlers(
            manager,
            "p1",
            active_root,
            cfg,
            strict_guard,
            reference_repos={"v1-be": (ref_root, cfg)},
        )
    )
    blocked_payload, is_err_blocked = _decode_tool_result(
        await strict_tools["lsp_definition"](
            {"file_path": "src/Service.java", "line": 1, "character": 1, "repo": "v1-be"}
        )
    )
    assert is_err_blocked is True
    assert "越界" in blocked_payload["error"]
