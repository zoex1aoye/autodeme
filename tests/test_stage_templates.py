"""阶段模板文件编排与解析单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autodeme.assets.resolver import AssetResolutionError
from autodeme.compiler.compiler import PathGuard
from autodeme.workspace.stage_templates import (
    format_template_prompt_hint,
    prepare_stage_templates,
    resolve_stage_artifact,
)


def test_prepare_stage_templates_idempotent(tmp_path: Path) -> None:
    """重复调用 prepare_stage_templates 不应覆盖用户或代理已有编辑。"""
    temp_dir = tmp_path / "session_tmp"
    bundle1 = prepare_stage_templates(temp_dir, "req", revision=2)
    md_path = Path(bundle1.markdown_path)
    assert md_path.name == "req.md"
    assert md_path.parent == (temp_dir / "stages" / "rev_2").resolve()
    assert bundle1.plan_ir_path is None
    assert bundle1.allowed_write_paths == [str(md_path)]

    custom_text = "# 已编辑的需求\n\n用户补充了验收标准。\n"
    md_path.write_text(custom_text, encoding="utf-8")

    bundle2 = prepare_stage_templates(temp_dir, "req", revision=2)
    assert bundle2 == bundle1
    assert md_path.read_text(encoding="utf-8") == custom_text


def test_plan_stage_seeds_design_and_plan_ir(tmp_path: Path) -> None:
    """plan 阶段应同时生成 design.md 与 plan_ir.json，并注明仓库根目录 cwd 约定。"""
    temp_dir = tmp_path / "session_tmp"
    bundle = prepare_stage_templates(temp_dir, "plan", revision=1)

    design_path = Path(bundle.markdown_path)
    assert design_path.name == "design.md"
    assert bundle.plan_ir_path is not None
    ir_path = Path(bundle.plan_ir_path)
    assert ir_path.name == "plan_ir.json"
    assert bundle.allowed_write_paths == [str(design_path), str(ir_path)]

    design_text = design_path.read_text(encoding="utf-8")
    assert "仓库根目录" in design_text
    assert "-f backend/pom.xml" in design_text

    starter_ir = json.loads(ir_path.read_text(encoding="utf-8"))
    assert starter_ir == {
        "summary": "",
        "target_files": [],
        "forbidden_paths": [],
        "acceptance_commands": [],
        "required_symbols": [],
    }

    hint = format_template_prompt_hint(bundle)
    assert str(design_path) in hint
    assert str(ir_path) in hint
    assert "不污染业务仓库" in hint
    assert "严禁修改业务仓库任何文件" in hint


def test_resolve_prefers_filled_template_files(tmp_path: Path) -> None:
    """当模板文件已被修改时，应优先采用文件内容而非 final_text。"""
    bundle = prepare_stage_templates(tmp_path / "tmp", "plan", revision=1)
    Path(bundle.markdown_path).write_text("# 最终设计\n\n使用文件方案。", encoding="utf-8")
    Path(bundle.plan_ir_path).write_text(
        json.dumps(
            {
                "summary": "新增导出接口",
                "target_files": ["src/a.py", " src/a.py ", "src/b.py"],
                "forbidden_paths": ["src/secret.py"],
                "acceptance_commands": ["pytest -q"],
                "required_symbols": ["export_data"],
                "extra_ignored": "should_not_appear",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    fallback_called = False

    def _fallback(_: str) -> dict[str, object]:
        nonlocal fallback_called
        fallback_called = True
        return {"summary": "fallback"}

    resolved = resolve_stage_artifact(
        bundle,
        final_text="这段回退文本不应被采用",
        extract_fallback_plan_ir=_fallback,
    )
    assert not fallback_called
    assert resolved.source == "file"
    assert resolved.plan_ir_error is None
    assert "使用文件方案" in resolved.content_md
    assert resolved.plan_ir_updates == {
        "summary": "新增导出接口",
        "target_files": ["src/a.py", "src/b.py"],
        "forbidden_paths": ["src/secret.py"],
        "acceptance_commands": ["pytest -q"],
        "required_symbols": ["export_data"],
    }


def test_resolve_untouched_template_falls_back(tmp_path: Path) -> None:
    """模板文件未被修改时，应回退到 final_text 与 extract_fallback_plan_ir。"""
    bundle = prepare_stage_templates(tmp_path / "tmp", "plan", revision=1)
    resolved = resolve_stage_artifact(
        bundle,
        final_text="模型直接在对话中返回了设计说明",
        extract_fallback_plan_ir=lambda _: {
            "summary": "从对话提取",
            "target_files": ["app.py"],
        },
    )
    assert resolved.source == "fallback_text"
    assert resolved.plan_ir_error is None
    assert resolved.content_md == "模型直接在对话中返回了设计说明"
    assert resolved.plan_ir_updates == {
        "summary": "从对话提取",
        "target_files": ["app.py"],
    }


def test_resolve_malformed_plan_ir_surfaces_error(tmp_path: Path) -> None:
    """plan_ir.json 非法或字段类型错误时，必须显式返回 plan_ir_error。"""
    bundle = prepare_stage_templates(tmp_path / "tmp", "plan", revision=1)
    assert bundle.plan_ir_path is not None

    Path(bundle.plan_ir_path).write_text("{broken json", encoding="utf-8")
    fallback_called = False

    def _fallback(_: str) -> dict[str, object]:
        nonlocal fallback_called
        fallback_called = True
        return {"summary": "should_not_run"}

    resolved_bad_json = resolve_stage_artifact(
        bundle,
        final_text="设计文本",
        extract_fallback_plan_ir=_fallback,
    )
    assert not fallback_called
    assert resolved_bad_json.plan_ir_error is not None
    assert "解析失败" in resolved_bad_json.plan_ir_error
    assert resolved_bad_json.plan_ir_updates == {}

    Path(bundle.plan_ir_path).write_text('{"target_files": "not-a-list"}', encoding="utf-8")
    resolved_bad_shape = resolve_stage_artifact(bundle, final_text="设计文本")
    assert resolved_bad_shape.plan_ir_error is not None
    assert "字符串数组" in resolved_bad_shape.plan_ir_error


def test_resolve_generic_stage_untouched_detection(tmp_path: Path) -> None:
    """自定义 stage_id 使用 <stage_id>.md，未编辑时同样能正确回退。"""
    bundle = prepare_stage_templates(
        tmp_path / "tmp",
        "arch_review",
        revision=3,
        mode="interactive_readonly",
        stage_name="架构评审",
    )
    assert Path(bundle.markdown_path).name == "arch_review.md"
    resolved = resolve_stage_artifact(bundle, final_text="回退评审结论")
    assert resolved.source == "fallback_text"
    assert resolved.content_md == "回退评审结论"


def test_path_guard_compatibility_with_temp_roots(tmp_path: Path) -> None:
    """验证 PathGuard 行为：仓外路径不能直接放入 allowed_write_paths，需经 allowed_temp_roots。"""
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / "main.py").write_text("print('hi')\n", encoding="utf-8")

    session_tmp = tmp_path / "session_tmp"
    bundle = prepare_stage_templates(session_tmp, "plan", revision=1)

    # PathGuard.allowed_write_paths 会强制 ensure_within_root(project_root, p)，仓外绝对路径会报错
    with pytest.raises(AssetResolutionError):
        PathGuard(
            project_root=repo_root,
            allowed_write_paths=bundle.allowed_write_paths,
        )

    # 使用非空仓库内哨兵白名单 + allowed_temp_roots=[bundle.stage_dir]：
    # 可拦截业务仓库写入，同时允许写入 design.md 与 plan_ir.json
    guard = PathGuard(
        project_root=repo_root,
        allowed_write_paths=[".autodeme/nonexistent-readonly-sentinel"],
        allowed_temp_roots=[bundle.stage_dir],
    )
    ok_repo, _ = guard.check_write(repo_root / "main.py")
    assert not ok_repo

    ok_design, _ = guard.check_write(bundle.markdown_path)
    assert ok_design
    assert bundle.plan_ir_path is not None
    ok_ir, _ = guard.check_write(bundle.plan_ir_path)
    assert ok_ir


async def test_run_stage_turn_stores_templates_in_persistent_ledger_artifacts(
    tmp_path: Path,
) -> None:
    """确认阶段产物模板落在持久 artifacts/<task_id>/ 目录，而非易失系统临时目录。"""
    from autodeme.compiler.compiler import NodeCompiler
    from autodeme.db.vault import SecretVault
    from autodeme.ledger.store import LedgerStore
    from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
    from autodeme.workflow.machine import OrchestratorService
    from autodeme.workspace.isolation import SessionTempManager

    repo = tmp_path / "repo"
    repo.mkdir()
    ephemeral_base = tmp_path / "ephemeral_tmp"
    ledger_dir = tmp_path / "user_data"
    ledger = LedgerStore(ledger_dir / "ledger.sqlite3")
    await ledger.init()

    service = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(
            lambda _req, _g: NodeRunOutput(ok=True, summary="ok", final_text="ok", session_id="s1")
        ),
        temp_manager=SessionTempManager(base_dir=ephemeral_base),
        secret_vault=SecretVault(vault_dir=tmp_path / "vault", prefer_keyring=False),
    )
    proj = await service.register_project(repo, name="持久产物项目", template="default_4")
    sess = await service.create_session(proj.project_id, title="测试持久产物目录")
    await service.run_stage_turn(sess.task_id, "需求对齐")

    persistent_req = ledger_dir / "artifacts" / sess.task_id / "stages" / "rev_1" / "req.md"
    assert persistent_req.exists()
    assert not (ephemeral_base / sess.task_id / "stages").exists()
