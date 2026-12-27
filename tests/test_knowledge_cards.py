"""V1→V2 参考知识卡片一键沉淀、CRUD 与渐进式披露索引注入测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import PlanIR
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.workflow.machine import OrchestratorService


def _make_sample_project_dir(root: Path, name: str) -> Path:
    proj = root / name
    proj.mkdir(parents=True)
    (proj / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    return proj


async def test_promote_artifact_saves_only_in_ledger_and_supports_crud(
    tmp_path: Path,
) -> None:
    proj_dir = _make_sample_project_dir(tmp_path, "proj_a")
    before_files = sorted(p.relative_to(proj_dir).as_posix() for p in proj_dir.rglob("*"))

    db_path = tmp_path / "ledger_data" / "ledger.sqlite3"
    ledger = LedgerStore(db_path)
    await ledger.init()

    runner = FakeRunner(
        lambda _req, _guard: NodeRunOutput(
            ok=True,
            summary="V1 IAM 权限链路梳理完成",
            final_text="### 核心表结构\n- sys_user\n- sys_role\n\n详细正文标记: SECRET_BODY_XYZ",
        )
    )
    svc = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=runner)

    project = await svc.register_project(proj_dir, name="项目A")
    session = await svc.create_session(
        project.project_id,
        title="IAM 调研",
        plan=PlanIR(requirement="梳理 V1 IAM 登录与角色权限"),
    )
    await svc.run_stage_turn(session.task_id, "请梳理 V1 IAM 登录流程")

    card = await svc.promote_artifact_to_knowledge_card(
        session.task_id,
        "req",
        title="V1 IAM 权限链路",
        globs=["backend/services/auth/", "frontend/src/views/login/"],
    )

    # 1. 严格落在 ledger.knowledge_dir/<project_id>/ 下
    card_path = Path(card.file_path)
    assert card_path.is_file()
    expected_parent = (ledger.knowledge_dir / project.project_id).resolve()
    assert card_path.resolve().parent == expected_parent

    # 2. 目标仓库零写入
    after_files = sorted(p.relative_to(proj_dir).as_posix() for p in proj_dir.rglob("*"))
    assert after_files == before_files

    # 3. Listing & reading
    listed = await svc.list_knowledge_cards(project.project_id)
    assert len(listed) == 1
    assert listed[0].card_id == card.card_id
    assert listed[0].title == "V1 IAM 权限链路"
    assert listed[0].globs == ["backend/services/auth/", "frontend/src/views/login/"]

    raw_md = ledger.read_knowledge_card_content(listed[0])
    assert "alwaysApply: false" in raw_md
    assert "V1 IAM 权限链路" in raw_md
    assert "SECRET_BODY_XYZ" in raw_md

    # 4. Empty/missing stage artifact rejected
    with pytest.raises(ValueError, match="暂无可沉淀的产物内容"):
        await svc.promote_artifact_to_knowledge_card(
            session.task_id,
            "plan",
            title="不存在的方案",
        )

    # 5. Delete removes both DB row and markdown file
    await svc.delete_knowledge_card(card.card_id)
    assert await svc.list_knowledge_cards(project.project_id) == []
    assert not card_path.exists()
    assert ledger.read_knowledge_card_content(card) == ""


async def test_run_stage_turn_injects_only_own_project_card_index(tmp_path: Path) -> None:
    proj_a_dir = _make_sample_project_dir(tmp_path, "proj_a")
    proj_b_dir = _make_sample_project_dir(tmp_path, "proj_b")

    db_path = tmp_path / "ledger_data" / "ledger.sqlite3"
    ledger = LedgerStore(db_path)
    await ledger.init()

    runner = FakeRunner(
        lambda _req, _guard: NodeRunOutput(
            ok=True,
            summary="需求分析完成",
            final_text="正文独有标记 FULL_BODY_DO_NOT_INLINE_12345\n" + ("详情内容 " * 80),
        )
    )
    svc = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=runner)

    proj_a = await svc.register_project(proj_a_dir, name="项目A")
    proj_b = await svc.register_project(proj_b_dir, name="项目B")

    sess_a1 = await svc.create_session(
        proj_a.project_id,
        title="A 会话 1",
        plan=PlanIR(requirement="A 模块调研"),
    )
    await svc.run_stage_turn(sess_a1.task_id, "分析 A 模块")
    card_a = await svc.promote_artifact_to_knowledge_card(
        sess_a1.task_id,
        "req",
        title="项目A-订单链路参考",
        globs=["backend/order/"],
    )

    sess_b1 = await svc.create_session(
        proj_b.project_id,
        title="B 会话 1",
        plan=PlanIR(requirement="B 模块调研"),
    )
    await svc.run_stage_turn(sess_b1.task_id, "分析 B 模块")
    card_b = await svc.promote_artifact_to_knowledge_card(
        sess_b1.task_id,
        "req",
        title="项目B-无关机密卡片",
        globs=["backend/secret/"],
    )

    # 项目 A 的新会话应只看到 card_a 的索引与路径，不泄露全文也不泄露项目 B 卡片
    sess_a2 = await svc.create_session(
        proj_a.project_id,
        title="A 会话 2",
        plan=PlanIR(requirement="基于 V1 订单链路开发 V2"),
    )
    await svc.run_stage_turn(sess_a2.task_id, "设计 V2 订单接口")

    last_prompt = runner.recorded_requests[-1].task_prompt
    assert "项目A-订单链路参考" in last_prompt
    assert "backend/order/" in last_prompt
    assert card_a.file_path in last_prompt
    assert "alwaysApply=false" in last_prompt
    assert "FULL_BODY_DO_NOT_INLINE_12345" not in last_prompt
    assert "项目B-无关机密卡片" not in last_prompt
    assert card_b.file_path not in last_prompt
