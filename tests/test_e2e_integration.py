"""Ticket E4 主链集成测试：独立 E2E 会话、AuthProfile 凭证隔离、Compiler 工具注入与 UI 徽标。"""

from __future__ import annotations

from pathlib import Path

from nicegui import core, ui
from nicegui.testing import user_simulation

from autodeme.compiler.compiler import NodeCompiler
from autodeme.db.vault import SecretVault
from autodeme.e2e.spec import E2E_MCP_TOOLS, AuthProfile, RuntimeMode, RuntimeTarget
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    FrozenSnapshot,
    NodeSpec,
    PlanIR,
    StageDefinition,
    StageMode,
    TaskRecord,
)
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.ui.app import build_ui, create_demo_runner
from autodeme.workflow.machine import OrchestratorService


def test_e2e_legacy_models_backward_compat() -> None:
    st = StageDefinition.model_validate(
        {"id": "verify", "name": "自动验收", "mode": StageMode.GATE_VERIFY, "agent_id": "verifier"}
    )
    assert st.enable_e2e is None

    node = NodeSpec.model_validate(
        {"id": "verify", "role": "自动验收", "agent_asset_id": "verifier"}
    )
    assert node.enable_e2e is None

    snap = FrozenSnapshot.model_validate({"project_root": "/tmp/p", "plan": PlanIR().model_dump()})
    assert snap.e2e_enabled is False
    assert snap.e2e_target_id is None
    assert snap.e2e_tools == []

    task = TaskRecord.model_validate(
        {
            "task_id": "t1",
            "project_id": "p1",
            "project_root": "/tmp/p",
            "title": "legacy",
            "plan": PlanIR().model_dump(),
        }
    )
    assert task.e2e_target_id is None
    assert task.e2e_auth_profile_id is None


async def test_e2e_session_auth_vault_and_compiler_injection(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    vault = SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False)
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    compiler = NodeCompiler()
    service = OrchestratorService(
        ledger=ledger,
        compiler=compiler,
        runner=FakeRunner(lambda _req, _g: NodeRunOutput(ok=True, summary="ok")),
        secret_vault=vault,
    )

    project = await service.register_project(repo, name="E2E项目")
    target = RuntimeTarget(
        id="staging",
        name="测试环境 Staging",
        mode=RuntimeMode.REMOTE_URL,
        base_url="https://staging.example.com",
    )
    updated = project.model_copy(update={"runtime_targets": [target]})
    await service.update_project_config(updated)

    # 保存 AuthProfile：storageState 密文仅驻留 vault.enc，账本零明文泄露
    auth_prof = AuthProfile(
        profile_id="staging-sso",
        label="Staging SSO 登录态",
        mode="storage_state",
        allowed_origins=["https://staging.example.com"],
        validate_url="https://staging.example.com/api/me",
        secret_ref="vault:e2e:staging-sso",
    )
    await service.save_auth_profile(
        project.project_id,
        auth_prof,
        secret_payload='{"cookies":[{"name":"sid","value":"super-cookie-xyz"}]}',
    )
    assert b"super-cookie-xyz" not in (tmp_path / "ledger.sqlite3").read_bytes()
    assert b"super-cookie-xyz" not in vault.vault_file.read_bytes()
    assert "super-cookie-xyz" in (vault.resolve_secret("vault:e2e:staging-sso") or "")

    # 创建独立 E2E 会话
    e2e_sess = await service.create_e2e_session(
        project.project_id,
        target_id="staging",
        auth_profile_id="staging-sso",
    )
    assert len(e2e_sess.stages) == 1
    assert e2e_sess.stages[0].mode == StageMode.GATE_VERIFY
    assert e2e_sess.stages[0].enable_e2e is True
    assert e2e_sess.e2e_target_id == "staging"
    assert e2e_sess.e2e_auth_profile_id == "staging-sso"

    # 验证 NodeCompiler 注入窄 E2E MCP 工具，且不含任何凭证明文
    snap = FrozenSnapshot(
        project_root=str(repo),
        plan=PlanIR(requirement="验证登录态下订单列表"),
        nodes={
            "verify": NodeSpec(
                id="verify", role="验收", agent_asset_id="verifier", enable_e2e=True
            ),
            "__title__": NodeSpec(id="__title__", role="标题", agent_asset_id="verifier"),
        },
        e2e_enabled=True,
        e2e_target_id="staging",
        e2e_auth_profile_id="staging-sso",
        e2e_tools=list(E2E_MCP_TOOLS),
    )
    compiled_verify = compiler.compile(snap, "verify", task_prompt="跑 E2E")
    assert compiled_verify.e2e_enabled is True
    assert compiled_verify.e2e_tool_names == E2E_MCP_TOOLS
    assert "super-cookie-xyz" not in compiled_verify.system_prompt

    compiled_title = compiler.compile(snap, "__title__", task_prompt="生成标题")
    assert compiled_title.e2e_enabled is False
    assert compiled_title.e2e_tool_names == []

    # 清理
    await service.delete_auth_profile(project.project_id, "staging-sso")
    assert vault.resolve_secret("vault:e2e:staging-sso") is None
    await service.aclose()


async def test_ui_renders_e2e_binding_badge_and_dialog(tmp_path: Path) -> None:
    repo = tmp_path / "ui_e2e_proj"
    repo.mkdir()
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=create_demo_runner(),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )
    proj = await service.register_project(repo, name="UIE2E项目", template="default_4")
    await service.update_project_config(
        proj.model_copy(
            update={
                "runtime_targets": [
                    RuntimeTarget(
                        id="local-stack",
                        name="本地全栈",
                        mode=RuntimeMode.NATIVE_PROCESS,
                    )
                ]
            }
        )
    )
    await service.create_e2e_session(proj.project_id, target_id="local-stack", title="独立E2E会话")

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_not_see("E2E: 本地全栈 (native_process)")
        user.find(kind=ui.button, content="会话设置").click()
        await user.should_see("会话设置（仅对当前会话生效）")
        user.find(kind=ui.tab, content="E2E 目标").click()
        await user.should_see("运行目标")
        await user.should_see("应用到本会话")


async def test_p0_upstream_artifact_handoff_empty_gate_block_and_lease_cwd_lookup(
    tmp_path: Path,
) -> None:
    from autodeme.models import TaskStatus
    from autodeme.semantic.spec import LspConfig

    repo = tmp_path / "p0_repo"
    repo.mkdir()
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    recorded_prompts: list[str] = []

    def _handler(req, _guard):
        recorded_prompts.append(req.task_prompt)
        return NodeRunOutput(
            ok=True,
            summary="短摘要",
            final_text="MARKER_FULL_STAGE1_SPEC_" + ("X" * 500),
            session_id="s-p0",
        )

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(_handler),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )

    proj = await service.register_project(repo, name="P0回归项目", template="default_4")
    await service.update_project_config(
        proj.model_copy(update={"lsp": LspConfig(enabled=True, jdtls_xmx="3G")})
    )
    sess = await service.create_session(proj.project_id, title="P0回归会话")

    # 1. Stage 1 对话产出 >500 字全文并冻结进入 Stage 2
    await service.run_stage_turn(sess.task_id, "分析按职务控制数据权限的需求")
    await service.freeze_and_advance(sess.task_id)

    # 2. Stage 2 必须收到 Stage 1 冻结的完整正文（而非 300 字截断摘要）
    await service.run_stage_turn(sess.task_id, "基于上游需求出设计")
    assert "MARKER_FULL_STAGE1_SPEC_" in recorded_prompts[-1]
    assert "X" * 400 in recorded_prompts[-1]

    # 3. 缓存返回的是真实项目 LspConfig（jdtls_xmx == "3G"），非硬编码默认
    assert service.get_cached_lsp_config(str(repo)).jdtls_xmx == "3G"

    # 4. E2E 租约同时支持 task_id 与 cwd 查找
    from autodeme.e2e.loopback import NetworkExposurePolicy
    from autodeme.e2e.spec import RuntimeLease

    fake_lease = RuntimeLease(
        lease_id="lease-p0",
        task_id=sess.task_id,
        target_id="local",
        network_policy=NetworkExposurePolicy.LOOPBACK_ONLY,
        base_url="http://127.0.0.1:18080",
    )
    service.register_active_e2e_lease(sess.task_id, repo, fake_lease)
    assert service.get_active_e2e_lease(sess.task_id) is fake_lease
    assert service.get_active_e2e_lease(str(repo)) is fake_lease
    service.unregister_active_e2e_lease(sess.task_id, repo)
    assert service.get_active_e2e_lease(str(repo)) is None

    # 5. Stage 4 无任何闸门/验收命令/target_files/e2e_target 时必须 BLOCKED，严禁空跑 DONE
    verify_only = proj.stages[3].model_copy(update={"id": "verify_only"})
    empty_sess = await service.create_session(
        proj.project_id,
        title="空闸门会话",
        stages=[proj.stages[0], verify_only],
    )
    res_empty = await service.freeze_and_advance(empty_sess.task_id)
    assert res_empty.status == TaskStatus.BLOCKED
    assert "未配置任何确定性验收闸门" in (res_empty.error_message or "")
