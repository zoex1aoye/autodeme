"""覆盖 lsp_refresh MCP 工具、闸门命令合并与回显、debug.jsonl 脱敏追踪、会话/阶段模型优先级。"""

from __future__ import annotations

from pathlib import Path

from autodeme.compiler.compiler import NodeCompiler, PathGuard
from autodeme.db.vault import SecretVault
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    EndpointProfile,
    FrozenSnapshot,
    NodeSpec,
    PlanIR,
    StageMode,
)
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.mcp_tools import build_lsp_tool_handlers
from autodeme.semantic.spec import (
    LSP_MCP_TOOL_NAMES,
    TOOL_LSP_REFRESH,
    LspConfig,
    LspServerSpec,
    SemanticQueryResult,
)
from autodeme.workflow.machine import OrchestratorService


class _FakeLspClient:
    def __init__(self, spec: LspServerSpec, workspace_root: Path, timeout_seconds: float) -> None:
        self.spec = spec
        self.workspace_root = workspace_root
        self.timeout_seconds = timeout_seconds
        self.starts = 0
        self.stops = 0

    async def start(self) -> None:
        self.starts += 1

    async def stop(self) -> None:
        self.stops += 1

    async def find_symbol(
        self, query: str, file_path: str | Path | None = None
    ) -> SemanticQueryResult:
        return SemanticQueryResult(ok=True, operation="find_symbol")

    async def definition(
        self, file_path: str | Path, line: int, character: int
    ) -> SemanticQueryResult:
        return SemanticQueryResult(ok=True, operation="definition")

    async def references(
        self,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        include_declaration: bool = False,
    ) -> SemanticQueryResult:
        return SemanticQueryResult(ok=True, operation="references")

    async def diagnostics(self, file_path: str | Path | None = None) -> SemanticQueryResult:
        return SemanticQueryResult(ok=True, operation="diagnostics")


async def test_lsp_refresh_evicts_and_restarts_and_guards_path(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    java_file = repo / "App.java"
    java_file.write_text("class App {}\n", encoding="utf-8")

    spec = LspServerSpec(
        server_id="jdtls",
        languages=["java"],
        file_extensions=[".java"],
        command="fake-jdtls",
    )
    monkeypatch.setattr(
        "autodeme.semantic.manager.resolve_server_specs",
        lambda *_a, **_kw: ([spec], []),
    )

    created: list[_FakeLspClient] = []

    def _factory(s: LspServerSpec, root: Path, timeout: float) -> _FakeLspClient:
        cli = _FakeLspClient(s, root, timeout)
        created.append(cli)
        return cli

    mgr = LspClientManager(client_factory=_factory)
    cfg = LspConfig(enabled=True)
    guard = PathGuard(repo)

    # 先启动一个实例
    await mgr.query_diagnostics("p1", repo, cfg, file_path="App.java")
    assert len(created) == 1
    assert created[0].starts == 1 and created[0].stops == 0

    handlers = build_lsp_tool_handlers(mgr, "p1", repo, cfg, guard)
    refresh_tool = next(h for h in handlers if h.__name__ == TOOL_LSP_REFRESH)

    # 越界路径被 PathGuard 拒绝
    blocked = await refresh_tool({"file_path": "../secret.java"})
    assert blocked["isError"] is True

    # 正常刷新：停止旧实例并重启新实例
    res = await refresh_tool({"file_path": "App.java", "restart": True})
    assert res["isError"] is False
    assert created[0].stops == 1
    assert len(created) == 2 and created[1].starts == 1


def test_compiler_prompt_includes_lsp_refresh_guidance(tmp_path: Path) -> None:
    compiler = NodeCompiler()
    snap = FrozenSnapshot(
        project_root=str(tmp_path),
        execution_cwd=str(tmp_path),
        plan=PlanIR(requirement="test"),
        lsp_enabled=True,
        lsp_tools=list(LSP_MCP_TOOL_NAMES),
        nodes={"plan": NodeSpec(id="plan", role="方案", agent_asset_id="architect")},
    )
    req = compiler.compile(snap, "plan", task_prompt="分析代码")
    assert f"mcp__autodeme_lsp__{TOOL_LSP_REFRESH}" in req.system_prompt
    assert "刷新语言服务器索引" in req.system_prompt


async def test_debug_events_redact_secrets_and_model_priority(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    target = repo / "a.txt"
    target.write_text("hello\n", encoding="utf-8")

    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    seen_models: list[str] = []

    def _handler(req, _guard):
        seen_models.append(req.model)
        return NodeRunOutput(ok=True, summary="ok", final_text="ok", session_id="s1")

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(_handler),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )
    await service.save_endpoint_profile(
        EndpointProfile(
            endpoint_id="ep-1",
            name="测试端点",
            default_model="hy4",
            is_default=True,
        )
    )
    proj = await service.register_project(repo, name="模型与调试项目", template="default_4")
    sess = await service.create_session(proj.project_id, title="测试模型选择")

    # 1) 未覆盖时继承端点默认模型 hy4
    await service.run_stage_turn(sess.task_id, "第一轮")
    assert seen_models[-1] == "hy4"

    # 2) 会话级覆盖优先于端点默认模型
    await service.update_session_model(sess.task_id, "claude-sonnet-4")
    await service.run_stage_turn(sess.task_id, "第二轮")
    assert seen_models[-1] == "claude-sonnet-4"

    # 3) 阶段显式模型（非 auto）优先于会话级覆盖
    custom_stages = [
        s.model_copy(update={"model": "gpt-5-mini"})
        if s.mode == StageMode.INTERACTIVE_READONLY
        else s
        for s in proj.stages
    ]
    await service.update_project_config(proj.model_copy(update={"stages": custom_stages}))
    sess2 = await service.create_session(proj.project_id, title="阶段模型优先")
    await service.update_session_model(sess2.task_id, "claude-sonnet-4")
    await service.run_stage_turn(sess2.task_id, "第三轮")
    assert seen_models[-1] == "gpt-5-mini"

    # 4) 验证 debug.jsonl 事件与敏感字段脱敏
    ledger.append_debug_event(
        sess.task_id,
        "auth_check",
        payload={"api_key": "sk-secret-123", "nested": {"password": "pw", "ok": True}},
    )
    events = ledger.read_debug_events(sess.task_id)
    assert any(e["event"] == "stage_start" for e in events)
    assert any(e["event"] == "stage_end" for e in events)
    auth_ev = next(e for e in events if e["event"] == "auth_check")
    assert auth_ev["payload"]["api_key"] == "[REDACTED]"
    assert auth_ev["payload"]["nested"]["password"] == "[REDACTED]"
    assert auth_ev["payload"]["nested"]["ok"] is True


async def test_verify_merges_plan_acceptance_commands_and_echoes_rendered(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    f = repo / "src" / "a.txt"
    f.write_text("hi\n", encoding="utf-8")

    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    def _handler(req, _guard):
        if req.node_id == "plan":
            return NodeRunOutput(
                ok=True,
                summary="plan",
                final_text=(
                    "设计完成\n```json:plan_ir\n"
                    '{"target_files": ["src/a.txt"], "acceptance_commands": ["echo FROM_PLAN"]}\n'
                    "```"
                ),
                session_id="s-plan",
            )
        return NodeRunOutput(ok=True, summary="ok", final_text="ok", session_id="s-other")

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(_handler),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )
    proj = await service.register_project(repo, name="合并闸门项目", template="default_4")
    await service.update_project_config(
        proj.model_copy(update={"acceptance_commands": ["echo FROM_PROJ"]})
    )
    sess = await service.create_session(proj.project_id, title="合并命令测试")
    await service.run_stage_turn(sess.task_id, "需求")
    await service.freeze_and_advance(sess.task_id)
    await service.run_stage_turn(sess.task_id, "方案")
    done = await service.freeze_and_advance(sess.task_id, auto_run_verify=True)
    assert done.status.value == "done"

    verify_receipt = next(r for r in done.receipts if r.node_id == "verify")
    summaries = "\n".join(g.summary for g in verify_receipt.gate_results)
    assert "echo FROM_PROJ" in summaries
    assert "echo FROM_PLAN" in summaries


def test_extract_failure_snippet_prefers_maven_error_over_jdk_warning() -> None:
    from autodeme.workflow.machine import _extract_failure_snippet

    stdout = (
        "[INFO] Compiling...\n"
        "[ERROR] Failed to execute goal maven-compiler-plugin:testCompile\n"
        "[ERROR] /tmp/DataScopeSpecCompatTest.java:[55,50] 不兼容的类型: List 无法转换为 Set\n"
        "[ERROR] -> [Help 1]\n"
        "[ERROR] [Help 1] http://cwiki.apache.org/confluence/display/MAVEN/MavenExecutionException\n"
        "[ERROR] To see the full stack trace of the errors, re-run Maven with the -e switch.\n"
        "[ERROR] Re-run Maven using the -X switch\n"
        "[ERROR] After correcting the problems, you can resume the build with the command\n"
        "[ERROR]   mvn <args> -rf :framework-common\n"
    )
    stderr = (
        "WARNING: Dynamic loading of agents will be disallowed by default in a future release\n"
    )
    snippet = _extract_failure_snippet(stdout, stderr)
    assert "DataScopeSpecCompatTest.java:[55,50]" in snippet
    assert "WARNING:" not in snippet
