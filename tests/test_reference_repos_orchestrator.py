"""Ticket R2 测试：只读参考仓库编译器隔离、策略 A 会话挂载、缓存与全局 LSP 预算。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autodeme.compiler.compiler import NodeCompiler, PathGuard
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    FrozenSnapshot,
    GlobalLspBudget,
    NodeSpec,
    PlanIR,
    ReferenceRepo,
)
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.workflow.machine import OrchestratorService


async def _make_service(tmp_path: Path) -> tuple[OrchestratorService, LedgerStore, FakeRunner]:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    runner = FakeRunner(
        lambda _req, _guard: NodeRunOutput(
            ok=True,
            summary="完成",
            final_text="对齐完成",
            session_id="fake-sess-1",
            raw_log="ok",
        )
    )
    svc = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=runner,
    )
    return svc, ledger, runner


def _make_sample_workspace(tmp_path: Path) -> tuple[Path, Path, Path]:
    main_repo = tmp_path / "main-app"
    ref_be = tmp_path / "v1-be"
    ref_fe = tmp_path / "v1-fe"
    for d in (main_repo, ref_be, ref_fe):
        d.mkdir()
    (main_repo / "app.py").write_text("print('main')\n", encoding="utf-8")
    (ref_be / "src").mkdir()
    (ref_be / "src" / "OrderService.java").write_text("class OrderService {}\n", encoding="utf-8")
    (ref_be / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")
    (ref_fe / "index.ts").write_text("export const v = 1;\n", encoding="utf-8")
    return main_repo, ref_be, ref_fe


@pytest.mark.asyncio
async def test_create_session_defaults_to_mounting_all_reference_repos(tmp_path: Path) -> None:
    svc, _ledger, _runner = await _make_service(tmp_path)
    main_repo, ref_be, ref_fe = _make_sample_workspace(tmp_path)

    project = await svc.register_project(main_repo, name="Main")
    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(
            id="ref-be",
            alias="v1-be",
            root_path=str(ref_be),
            purpose="旧版后端服务",
            enable_lsp=True,
        ),
    )
    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(
            id="ref-fe",
            alias="v1-fe",
            root_path=str(ref_fe),
            purpose="旧版前端",
            enable_lsp=False,
        ),
    )

    session = await svc.create_session(project.project_id, title="迁移订单")
    assert session.mounted_ref_repo_ids == ["ref-be", "ref-fe"]


@pytest.mark.asyncio
async def test_update_session_reference_repos_is_session_scoped(tmp_path: Path) -> None:
    svc, _ledger, _runner = await _make_service(tmp_path)
    main_repo, ref_be, ref_fe = _make_sample_workspace(tmp_path)

    project = await svc.register_project(main_repo, name="Main")
    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(id="ref-be", alias="v1-be", root_path=str(ref_be), enable_lsp=True),
    )
    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(id="ref-fe", alias="v1-fe", root_path=str(ref_fe), enable_lsp=False),
    )

    sess_a = await svc.create_session(project.project_id, title="会话 A")
    sess_b = await svc.create_session(project.project_id, title="会话 B")

    updated_a = await svc.update_session_reference_repos(sess_a.task_id, ["ref-fe"])
    assert updated_a.mounted_ref_repo_ids == ["ref-fe"]

    reloaded_b = await svc.get_session(sess_b.task_id)
    assert reloaded_b.mounted_ref_repo_ids == ["ref-be", "ref-fe"]

    reloaded_proj = await svc.get_project(project.project_id)
    assert [r.id for r in reloaded_proj.reference_repos] == ["ref-be", "ref-fe"]

    with pytest.raises(ValueError, match="未知的参考仓库 ID"):
        await svc.update_session_reference_repos(sess_a.task_id, ["ref-unknown"])


@pytest.mark.asyncio
async def test_save_reference_repo_validation(tmp_path: Path) -> None:
    svc, _ledger, _runner = await _make_service(tmp_path)
    main_repo, ref_be, ref_fe = _make_sample_workspace(tmp_path)
    project = await svc.register_project(main_repo, name="Main")

    with pytest.raises(ValueError, match="alias 不能为空"):
        await svc.save_reference_repo(
            project.project_id,
            ReferenceRepo(id="ref-1", alias="   ", root_path=str(ref_be)),
        )

    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(id="ref-1", alias="v1-be", root_path=str(ref_be)),
    )
    with pytest.raises(ValueError, match="alias 已存在"):
        await svc.save_reference_repo(
            project.project_id,
            ReferenceRepo(id="ref-2", alias="v1-be", root_path=str(ref_fe)),
        )

    deleted = await svc.delete_reference_repo(project.project_id, "ref-1")
    assert deleted.reference_repos == []


def test_compiler_reference_repo_readonly_boundary_and_prompt(tmp_path: Path) -> None:
    main_repo, ref_be, ref_fe = _make_sample_workspace(tmp_path)
    ref_file = ref_be / "src" / "OrderService.java"
    ref_env = ref_be / ".env"

    snapshot = FrozenSnapshot(
        project_root=str(main_repo),
        execution_cwd=str(main_repo),
        plan=PlanIR(requirement="对照旧版重构", target_files=["app.py"]),
        nodes={
            "plan": NodeSpec(
                id="plan",
                role="方案对齐",
                agent_asset_id="preset:architect",
                tools=["Read", "Grep"],
                allowed_tools=["Read"],
                allowed_write_paths=["app.py"],
            )
        },
        reference_repos=[
            ReferenceRepo(
                id="ref-be",
                alias="v1-be",
                root_path=str(ref_be),
                purpose="旧版后端",
                enable_lsp=True,
            ),
            ReferenceRepo(
                id="ref-fe",
                alias="v1-fe",
                root_path=str(ref_fe),
                purpose="旧版前端",
                enable_lsp=False,
            ),
        ],
    )

    req = NodeCompiler().compile(snapshot, "plan", task_prompt="分析订单服务")
    resolved_be = str(ref_be.resolve())
    resolved_fe = str(ref_fe.resolve())

    # 仅加入 allowed_read_roots，绝不加入 allowed_write_paths
    assert resolved_be in req.allowed_read_roots
    assert resolved_fe in req.allowed_read_roots
    assert resolved_be not in req.allowed_write_paths
    assert resolved_fe not in req.allowed_write_paths
    assert len(req.reference_repos) == 2
    assert req.reference_repos[0]["alias"] == "v1-be"
    assert req.reference_repos[0]["enable_lsp"] is True

    # Prompt 包含引用前缀与 repo="v1-be" 提示及只读约束
    assert "[<alias>] path:Lxx" in req.system_prompt
    assert "[v1-be]" in req.system_prompt
    assert 'repo="v1-be"' in req.system_prompt
    assert ".codebuddy/" in req.system_prompt

    # PathGuard 边界校验：可读代码文件、不可写参考仓、敏感 .env 仍被阻断
    guard = PathGuard(
        project_root=main_repo,
        allowed_write_paths=req.allowed_write_paths,
        allowed_read_roots=req.allowed_read_roots,
        forbidden_paths=req.forbidden_paths,
    )
    ok_read, _ = guard.check_read(ref_file)
    ok_write, _ = guard.check_write(ref_file)
    ok_env, _ = guard.check_read(ref_env)

    assert ok_read is True
    assert ok_write is False
    assert ok_env is False


@pytest.mark.asyncio
async def test_save_global_lsp_budget_persists_and_applies(tmp_path: Path) -> None:
    svc, ledger, _runner = await _make_service(tmp_path)

    budget = GlobalLspBudget(
        max_clients=5,
        total_memory_mb=4096,
        per_jdtls_mb=2048,
        per_vtsls_mb=512,
        idle_ttl_seconds=180.0,
    )
    saved = await svc.save_global_lsp_budget(budget)
    assert saved.effective_max_clients() == 2

    loaded_from_svc = await svc.get_global_lsp_budget()
    loaded_from_ledger = await ledger.get_global_lsp_budget()
    assert loaded_from_svc == budget
    assert loaded_from_ledger == budget

    snap = svc.get_lsp_status_snapshot()
    assert snap["max_clients"] == 2
    assert svc.lsp_manager.status_snapshot()["max_clients"] == 2


@pytest.mark.asyncio
async def test_run_stage_turn_caches_mounted_lsp_reference_repos(tmp_path: Path) -> None:
    svc, _ledger, runner = await _make_service(tmp_path)
    main_repo, ref_be, ref_fe = _make_sample_workspace(tmp_path)

    project = await svc.register_project(main_repo, name="Main")
    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(
            id="ref-be",
            alias="v1-be",
            root_path=str(ref_be),
            purpose="旧版后端",
            enable_lsp=True,
        ),
    )
    await svc.save_reference_repo(
        project.project_id,
        ReferenceRepo(
            id="ref-fe",
            alias="v1-fe",
            root_path=str(ref_fe),
            purpose="旧版前端",
            enable_lsp=False,
        ),
    )

    session = await svc.create_session(project.project_id, title="测试缓存")
    await svc.run_stage_turn(session.task_id, "请对照 v1-be 梳理接口")

    cached = svc.get_cached_reference_repos(project.root_path)
    assert list(cached.keys()) == ["v1-be"]
    assert cached["v1-be"][0] == str(ref_be.resolve())

    # 验证传给 runner 的 compiled request 中已挂载两个参考仓库
    assert len(runner.recorded_requests) >= 1
    stage_req = next(r for r in runner.recorded_requests if r.node_id != "__title__")
    assert [r["alias"] for r in stage_req.reference_repos] == ["v1-be", "v1-fe"]
