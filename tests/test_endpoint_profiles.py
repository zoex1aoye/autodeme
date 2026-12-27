"""全局多企业 SDK 端点配置、三层覆盖优先级、API Key 隔离与 401 智能诊断测试。"""

from __future__ import annotations

from pathlib import Path

from nicegui import core, ui
from nicegui.testing import user_simulation

from autodeme.compiler.compiler import NodeCompiler
from autodeme.db.vault import SecretVault
from autodeme.ledger.store import LedgerStore
from autodeme.models import EndpointProfile
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput, diagnose_sdk_auth_error
from autodeme.ui.app import build_ui, create_demo_runner
from autodeme.workflow.machine import OrchestratorService


def test_diagnose_sdk_auth_error_actionable_hints() -> None:
    msg_intl = diagnose_sdk_auth_error(
        "401 Authentication required (https://www.codebuddy.ai)",
        base_url=None,
    )
    assert "全局设置" in msg_intl and "cloudhosted" in msg_intl

    msg_ent = diagnose_sdk_auth_error(
        "401 Authentication required",
        base_url="https://ent.example.com/v2",
    )
    assert "ent.example.com/v2" in msg_ent and "/login" in msg_ent

    plain = diagnose_sdk_auth_error("some other timeout error")
    assert "全局设置" not in plain


async def test_endpoint_three_tier_precedence_and_secret_isolation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    vault = SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False)
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(lambda _r, _g: NodeRunOutput(ok=True, summary="ok")),
        secret_vault=vault,
    )

    # 1. 保存全局默认端点 + 企业端点（自动补齐 /v2，API Key 仅落 vault.enc）
    ep_global = await service.save_endpoint_profile(
        EndpointProfile(
            endpoint_id="global-def",
            name="全局默认端点",
            internet_env="cloudhosted",
            base_url="https://global.example.com",
            is_default=True,
        )
    )
    assert ep_global.base_url == "https://global.example.com/v2"

    ep_corp = await service.save_endpoint_profile(
        EndpointProfile(
            endpoint_id="ent-cloud",
            name="企业云端点",
            internet_env="cloudhosted",
            base_url="https://ent.example.com/v2",
            is_default=False,
        ),
        api_key="sk-endpoint-secret-xyz",
    )
    assert ep_corp.secret_ref == "vault:endpoint:ent-cloud"
    assert b"sk-endpoint-secret-xyz" not in (tmp_path / "ledger.sqlite3").read_bytes()
    assert b"sk-endpoint-secret-xyz" not in vault.vault_file.read_bytes()

    # 2. 全局默认生效
    proj = await service.register_project(repo, name="EP测试项目")
    sess = await service.create_session(proj.project_id, title="端点优先级会话")
    env1, chosen1 = await service.resolve_effective_endpoint_env(proj, sess)
    assert chosen1 is not None and chosen1.endpoint_id == "global-def"
    assert env1["CODEBUDDY_BASE_URL"] == "https://global.example.com/v2"

    # 3. 项目默认覆盖全局默认
    proj = await service.update_project_config(
        proj.model_copy(update={"default_endpoint_id": "ent-cloud"})
    )
    env2, chosen2 = await service.resolve_effective_endpoint_env(proj, sess)
    assert chosen2 is not None and chosen2.endpoint_id == "ent-cloud"
    assert env2["CODEBUDDY_API_KEY"] == "sk-endpoint-secret-xyz"

    # 3.1 编译器在显式注入 CODEBUDDY_API_KEY 时自动剥离宿主 CODEBUDDY_AUTH_TOKEN，防止混用串号
    import os

    old_tok = os.environ.get("CODEBUDDY_AUTH_TOKEN")
    os.environ["CODEBUDDY_AUTH_TOKEN"] = "host-oauth-token-should-be-stripped"
    try:
        clean_api_key_env = service.compiler._build_clean_env(env2)
        assert clean_api_key_env["CODEBUDDY_API_KEY"] == "sk-endpoint-secret-xyz"
        assert "CODEBUDDY_AUTH_TOKEN" not in clean_api_key_env
        clean_login_env = service.compiler._build_clean_env({})
        assert clean_login_env["CODEBUDDY_AUTH_TOKEN"] == "host-oauth-token-should-be-stripped"
    finally:
        if old_tok is None:
            os.environ.pop("CODEBUDDY_AUTH_TOKEN", None)
        else:
            os.environ["CODEBUDDY_AUTH_TOKEN"] = old_tok

    # 4. 会话级覆盖项目默认
    sess = await service.update_session_endpoint(sess.task_id, "global-def")
    env3, chosen3 = await service.resolve_effective_endpoint_env(proj, sess)
    assert chosen3 is not None and chosen3.endpoint_id == "global-def"
    assert "CODEBUDDY_API_KEY" not in env3

    # 5. 清除端点时同步删除 vault 密钥
    await service.delete_endpoint_profile("ent-cloud")
    assert vault.resolve_secret("vault:endpoint:ent-cloud") is None


async def test_ui_global_settings_dialog_and_session_endpoint_badge(tmp_path: Path) -> None:
    repo = tmp_path / "ui_ep_repo"
    repo.mkdir()
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=create_demo_runner(),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )
    proj = await service.register_project(repo, name="UI端点项目", template="default_4")
    await service.save_endpoint_profile(
        EndpointProfile(
            endpoint_id="ent-cloud",
            name="企业云端点",
            internet_env="cloudhosted",
            base_url="https://ent.example.com/v2",
            is_default=True,
        )
    )
    await service.create_session(proj.project_id, title="端点UI会话")

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("⚙ 全局设置")
        await user.should_not_see("端点: 企业云端点（全局默认）")
        user.find(kind=ui.button, content="会话设置").click()
        await user.should_see("会话设置（仅对当前会话生效）")
        user.find(kind=ui.tab, content="端点与模型").click()
        await user.should_see("SDK 端点")
        user.find(kind=ui.button, content="关闭").click()
        user.find(kind=ui.button, content="⚙ 全局设置").click()
        await user.should_see("全局设置")
        await user.should_see("SDK 端点")
        await user.should_see("https://ent.example.com/v2")
