"""UI UX 升级冒烟测试：Debug 筛选栏置顶、BLOCKED 一键回修按钮、实时轨迹与 Diff 审阅。"""

from __future__ import annotations

import inspect
from pathlib import Path

from nicegui import core
from nicegui.testing import user_simulation

from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import PlanIR, TaskStatus
from autodeme.ui.app import build_ui, create_demo_runner
from autodeme.ui.components.stage_workspace import StageWorkspacePanel
from autodeme.workflow.machine import OrchestratorService


async def _make_service(tmp_path: Path) -> OrchestratorService:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    return OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=create_demo_runner(),
    )


def test_debug_events_panel_filter_row_above_container_and_reload() -> None:
    src = inspect.getsource(StageWorkspacePanel._render_debug_events_panel)
    filter_idx = src.find('label="事件类型"')
    container_idx = src.find("container = ui.column()")
    reload_def_idx = src.find("def _reload()")
    assert filter_idx != -1, "未找到事件类型筛选下拉框"
    assert container_idx != -1, "未找到 Debug 日志容器"
    assert reload_def_idx != -1, "未找到 _reload 定义"
    assert filter_idx < container_idx < reload_def_idx


async def test_ui_blocked_session_shows_repair_and_reverify_button(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)

    proj_dir = tmp_path / "plain_blocked"
    (proj_dir / ".codebuddy" / "rules").mkdir(parents=True)
    (proj_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    proj = await service.register_project(proj_dir, name="阻断测试项目", template="default_4")
    sess = await service.create_session(
        proj.project_id,
        "验收阻断会话",
        "测试验收失败后显示一键回修按钮",
        plan=PlanIR(
            requirement="测试验收失败后显示一键回修按钮",
            target_files=["app.py"],
        ),
    )
    await service.ledger.update_task(
        sess.task_id,
        status=TaskStatus.BLOCKED,
        error_message="自动验收闸门未通过：AssertionError",
    )

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("验收阻断会话")
        await user.should_see("自动验收闸门未通过：AssertionError")
        await user.should_see("一键回修并重验")
