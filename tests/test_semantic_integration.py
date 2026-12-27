"""LSP 底座与主链（models/compiler/workflow）集成测试（离线 FakeRunner，零网络）。"""

from __future__ import annotations

from pathlib import Path

from autodeme.assets.presets import default_4_stage_template, get_preset_agent
from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    FrozenSnapshot,
    NodeSpec,
    PlanIR,
    ProjectConfig,
    StageMode,
)
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.spec import LSP_MCP_TOOL_NAMES, LspConfig
from autodeme.workflow.machine import OrchestratorService


def test_models_backward_compat_without_lsp_fields() -> None:
    legacy_project_json = """
    {
        "project_id": "proj-legacy",
        "name": "Legacy",
        "root_path": "/tmp/legacy"
    }
    """
    proj = ProjectConfig.model_validate_json(legacy_project_json)
    assert proj.lsp.enabled is False

    legacy_snapshot_json = """
    {
        "schema_version": "2.0",
        "project_root": "/tmp/legacy",
        "plan": {
            "task_id": "t1",
            "title": "Legacy Task",
            "requirement": "req"
        }
    }
    """
    snap = FrozenSnapshot.model_validate_json(legacy_snapshot_json)
    assert snap.schema_version == "2.0"
    assert snap.lsp_enabled is False
    assert snap.lsp_tools == []


def test_compiler_injects_lsp_guidance_without_env_pollution(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    agent = get_preset_agent("req-analyst")
    node = NodeSpec(
        id="research",
        role="调研",
        agent_asset_id=agent.id,
        tools=["Read"],
        allowed_tools=["Read"],
        allowed_write_paths=[],
    )
    snap = FrozenSnapshot(
        project_root=str(ws),
        execution_cwd=str(ws),
        plan=PlanIR(task_id="t1", title="Test", requirement="查符号"),
        assets={agent.id: agent},
        nodes={node.id: node},
        lsp_enabled=True,
        lsp_tools=list(LSP_MCP_TOOL_NAMES),
    )

    compiler = NodeCompiler()
    req = compiler.compile(
        snap,
        node.id,
        task_prompt="调研 DemoService",
        env_overrides={"PATH": "/usr/bin"},
    )
    assert req.lsp_enabled is True
    assert req.lsp_tool_names == list(LSP_MCP_TOOL_NAMES)
    assert "只读语义检索工具（LSP）" in req.system_prompt
    for tool_name in LSP_MCP_TOOL_NAMES:
        assert tool_name in req.tools
    # 环境变量白名单不应混入 JAVA_HOME / MAVEN_HOME / JDTLS_HOME
    assert "JAVA_HOME" not in req.env
    assert "MAVEN_HOME" not in req.env
    assert "JDTLS_HOME" not in req.env

    # 阶段显式关闭 LSP 时不注入
    disabled_node = node.model_copy(update={"enable_lsp": False})
    disabled_snap = snap.model_copy(update={"nodes": {disabled_node.id: disabled_node}})
    req_off = compiler.compile(disabled_snap, disabled_node.id, task_prompt="调研")
    assert req_off.lsp_enabled is False
    assert req_off.lsp_tool_names == []
    assert "只读语义检索工具（LSP）" not in req_off.system_prompt

    # __title__ 节点永不挂载 LSP
    title_node = node.model_copy(update={"id": "__title__", "enable_lsp": True})
    title_snap = snap.model_copy(update={"nodes": {"__title__": title_node}})
    req_title = compiler.compile(title_snap, "__title__", task_prompt="生成标题")
    assert req_title.lsp_enabled is False
    assert req_title.lsp_tool_names == []


class _SpyLspManager(LspClientManager):
    def __init__(self) -> None:
        super().__init__()
        self.shutdown_workspaces: list[str] = []
        self.invalidated_workspaces: list[str] = []
        self.shutdown_projects: list[str] = []
        self.closed = False

    async def shutdown_workspace(self, workspace_root: str | Path) -> int:
        self.shutdown_workspaces.append(str(Path(workspace_root).resolve(strict=False)))
        return 0

    async def invalidate_workspace(self, workspace_root: str | Path) -> int:
        self.invalidated_workspaces.append(str(Path(workspace_root).resolve(strict=False)))
        return 0

    async def shutdown_project(self, project_id: str) -> int:
        self.shutdown_projects.append(project_id)
        return 0

    async def aclose(self) -> int:
        self.closed = True
        return 0


async def test_orchestrator_lsp_toggle_and_lifecycle_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")

    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    spy_lsp = _SpyLspManager()
    runner = FakeRunner(
        lambda _req, _guard: NodeRunOutput(ok=True, summary="已完成只读分析", num_turns=1)
    )
    svc = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=runner,
        lsp_manager=spy_lsp,
    )

    stages = default_4_stage_template()
    # 默认开启项目级 LSP，验证第二阶段显式关闭能生效
    for st in stages:
        if st.mode == StageMode.INTERACTIVE_READONLY and st.id == "design":
            st.enable_lsp = False

    project = ProjectConfig(
        project_id="p-lsp",
        name="LSP Demo",
        root_path=str(repo),
        stages=stages,
        lsp=LspConfig(enabled=True),
    )
    await svc.ledger.save_project(project)

    sess = await svc.create_session(
        project.project_id, requirement="测试 LSP 开关", title="LSP测试"
    )
    await svc.run_stage_turn(sess.task_id, "分析需求")
    assert runner.recorded_requests[-1].lsp_enabled is True
    assert runner.recorded_requests[-1].lsp_tool_names == list(LSP_MCP_TOOL_NAMES)

    # 删除项目时触发 LSP 清理
    await svc.delete_project(project.project_id)
    assert project.project_id in spy_lsp.shutdown_projects

    await svc.aclose()
    assert spy_lsp.closed is True
