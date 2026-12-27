"""只读参考仓库与全局 LSP 预算 UI 离线冒烟测试。"""

from __future__ import annotations

from pathlib import Path

from nicegui import core, ui
from nicegui.testing import user_simulation

from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import ReferenceRepo
from autodeme.ui.app import build_ui, create_demo_runner
from autodeme.workflow.machine import OrchestratorService


async def _make_service(tmp_path: Path) -> OrchestratorService:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    return OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=create_demo_runner(),
    )


async def test_ui_reference_repo_badge_and_global_lsp_budget(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)
    proj_dir = tmp_path / "main_proj"
    ref_dir = tmp_path / "v1_be_ref"
    proj_dir.mkdir()
    ref_dir.mkdir()

    proj = await service.register_project(proj_dir, name="参考仓测试项目", template="default_4")
    await service.save_reference_repo(
        proj.project_id,
        ReferenceRepo(
            id="ref-v1",
            alias="v1-be",
            root_path=str(ref_dir),
            purpose="旧版后端对照",
            enable_lsp=True,
        ),
    )
    await service.create_session(proj.project_id, title="挂载参考仓会话")

    # 1. 验证会话顶栏极简化：参考仓收进「会话设置」弹窗
    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_not_see("参考仓: 1/1")
        user.find(kind=ui.button, content="会话设置").click()
        await user.should_see("会话设置（仅对当前会话生效）")
        user.find(kind=ui.tab, content="参考仓库").click()
        await user.should_see("v1-be")
        await user.should_see("应用到本会话")

    # 2. 验证项目配置弹窗「参考仓库」Tab
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        user.find(kind=ui.button, content="配置").click()
        await user.should_see("参考仓库")
        user.find(kind=ui.tab, content="参考仓库").click()
        await user.should_see("新增参考仓库")
        await user.should_see("v1-be")
        # 点击条目上的编辑图标，验证原地弹窗编辑态
        from nicegui.testing.user_interaction import UserInteraction

        edit_btns = sorted(
            (
                b
                for b in user.find(kind=ui.button).elements
                if getattr(b, "_props", {}).get("icon") == "edit"
            ),
            key=lambda b: b.id,
        )
        assert edit_btns
        UserInteraction(user, {edit_btns[-1]}, ui.button).click()
        await user.should_see("编辑只读参考仓库")
        await user.should_see("别名：v1-be")
        user.find(kind=ui.button, content="取消").click()
        # 点击新增按钮，验证新增弹窗
        user.find(kind=ui.button, content="新增参考仓库").click()
        await user.should_see("浏览目录")

    # 3. 验证全局设置弹窗「全局 LSP 预算」区块
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        user.find(kind=ui.button, content="⚙ 全局设置").click()
        await user.should_see("全局 LSP 预算")
        await user.should_see("保存 LSP 预算")
