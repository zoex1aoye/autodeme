"""测试 U2：轻量进度追踪、验收阻断一键自修复与按文件 Diff 预览（含敏感文件过滤）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import GateCheckResult, PlanIR, Receipt, TaskStatus
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.workflow.machine import OrchestratorService


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.check_call(["git", "-C", str(repo), "init"], stdout=subprocess.DEVNULL)
    subprocess.check_call(["git", "-C", str(repo), "config", "user.email", "t@e.com"])
    subprocess.check_call(["git", "-C", str(repo), "config", "user.name", "T"])
    subprocess.check_call(["git", "-C", str(repo), "add", "-A"])
    subprocess.check_call(
        ["git", "-C", str(repo), "commit", "-m", "init"], stdout=subprocess.DEVNULL
    )


async def _make_orch(tmp_path: Path, handler) -> OrchestratorService:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    return OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(handler),
    )


async def test_progress_tracking_cap_and_retrieval(tmp_path: Path) -> None:
    orch = await _make_orch(tmp_path, lambda req, guard: NodeRunOutput(ok=True, summary="ok"))
    for i in range(125):
        orch.record_progress(
            "t1",
            node_id="implement",
            kind="tick",
            message=f"step-{i}",
            turn=i,
            detail=f"detail-{i}",
        )

    all_events = orch.get_recent_progress("t1", limit=200)
    assert len(all_events) == 100
    assert all_events[0]["message"] == "step-25"
    assert all_events[-1]["message"] == "step-124"
    assert set(all_events[-1].keys()) == {"ts", "node_id", "kind", "message", "turn", "detail"}

    recent_5 = orch.get_recent_progress("t1", limit=5)
    assert [e["message"] for e in recent_5] == [f"step-{i}" for i in range(120, 125)]
    assert orch.get_recent_progress("t1", limit=0) == []
    assert orch.get_recent_progress("unknown") == []


async def test_repair_failed_verify_succeeds_and_transitions_to_done(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    seen_prompts: list[str] = []

    def handler(req, guard) -> NodeRunOutput:
        seen_prompts.append(req.task_prompt)
        if req.node_id.startswith("patch_"):
            ok, resolved = guard.check_write("app.py")
            assert ok is True
            Path(resolved).write_text("VALUE = 42\n", encoding="utf-8")
            return NodeRunOutput(
                ok=True,
                summary="已修复断言失败",
                session_id="s-patch-1",
                modified_files=[resolved],
            )
        return NodeRunOutput(ok=True, summary="初始实现完成", session_id=f"s-{req.node_id}")

    orch = await _make_orch(tmp_path, handler)
    project = await orch.register_project(repo, name="RepairDemo", template="default_4")
    sess = await orch.create_session(
        project.project_id, title="修复测试", requirement="把 VALUE 改为 42"
    )

    # 推进到 verify 阶段并模拟验收失败 BLOCKED
    sess = await orch.ledger.update_task(
        sess.task_id,
        status=TaskStatus.BLOCKED,
        current_stage_index=3,
        plan=PlanIR(
            requirement="把 VALUE 改为 42",
            summary="修改 app.py",
            target_files=["app.py"],
            forbidden_paths=["secrets/"],
        ),
        error_message="出口闸门未通过: unit_test: AssertionError: expected 42 got 1",
    )
    await orch.ledger.append_receipt(
        sess.task_id,
        Receipt(
            node_id="verify",
            status="blocked",
            summary="确定性闸门未通过（1/1 项失败）",
            gate_results=[
                GateCheckResult(
                    name="unit_test",
                    passed=False,
                    summary="AssertionError: expected 42 got 1",
                )
            ],
        ),
    )

    def passing_gate(snap) -> GateCheckResult:
        text = (Path(snap.execution_cwd or snap.project_root) / "app.py").read_text(
            encoding="utf-8"
        )
        return GateCheckResult(
            name="unit_test",
            passed=("VALUE = 42" in text),
            summary="校验 VALUE == 42",
        )

    repaired = await orch.repair_failed_verify(sess.task_id, gates=[passing_gate])
    assert repaired.status == TaskStatus.DONE
    assert repaired.patch_count == 1
    assert repaired.error_message is None
    assert any("AssertionError: expected 42 got 1" in p for p in seen_prompts)
    assert any("app.py" in p for p in seen_prompts)

    events = orch.get_debug_events(sess.task_id)
    repair_events = [e for e in events if e.get("event") == "verify_repair"]
    assert len(repair_events) == 1
    assert repair_events[0]["payload"]["attempt"] == 1
    assert repair_events[0]["payload"]["status"] == "done"


async def test_repair_failed_verify_respects_retry_limit_and_status(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    called = False

    def handler(req, guard) -> NodeRunOutput:
        nonlocal called
        called = True
        return NodeRunOutput(ok=True, summary="should not run")

    orch = await _make_orch(tmp_path, handler)
    project = await orch.register_project(repo, name="LimitDemo", template="default_4")
    sess = await orch.create_session(project.project_id, title="上限测试", requirement="测试上限")

    with pytest.raises(RuntimeError, match="blocked"):
        await orch.repair_failed_verify(sess.task_id)

    await orch.ledger.update_task(
        sess.task_id,
        status=TaskStatus.BLOCKED,
        current_stage_index=3,
        patch_count=2,
        error_message="出口闸门未通过",
    )
    limited = await orch.repair_failed_verify(sess.task_id, max_auto_retries=2)
    assert limited.status == TaskStatus.BLOCKED
    assert limited.error_message is not None and "上限" in limited.error_message
    assert called is False

    events = orch.get_debug_events(sess.task_id)
    assert any(e.get("event") == "verify_repair_limit" for e in events)


async def test_get_workspace_file_diffs_skips_sensitive_and_handles_nongit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "app.py").write_text("VALUE = 99\n", encoding="utf-8")
    (repo / "new_module.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=should_not_leak\n", encoding="utf-8")
    (repo / "server.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
    (repo / "cookies.txt").write_text("sid=abc\n", encoding="utf-8")
    (repo / "auth_storageState.json").write_text("{}\n", encoding="utf-8")
    (repo / "vault.enc").write_text("ciphertext\n", encoding="utf-8")

    orch = await _make_orch(tmp_path, lambda req, guard: NodeRunOutput(ok=True, summary="ok"))
    project = await orch.register_project(repo, name="DiffDemo", template="default_4")
    sess = await orch.create_session(project.project_id, title="Diff 测试", requirement="检查 diff")

    diffs = await orch.get_workspace_file_diffs(sess.task_id, max_diff_chars=500)
    paths = [d["path"] for d in diffs]
    assert "app.py" in paths
    assert "new_module.py" in paths
    assert ".env" not in paths
    assert "server.pem" not in paths
    assert "cookies.txt" not in paths
    assert "auth_storageState.json" not in paths
    assert "vault.enc" not in paths

    by_path = {d["path"]: d for d in diffs}
    assert by_path["app.py"]["status"] == "M"
    assert "+VALUE = 99" in by_path["app.py"]["diff"]
    assert by_path["app.py"]["truncated"] is False
    assert by_path["new_module.py"]["status"] == "??"
    assert "+ line1" in by_path["new_module.py"]["diff"]

    # 截断校验
    trunc_diffs = await orch.get_workspace_file_diffs(sess.task_id, max_diff_chars=12)
    assert all(d["truncated"] for d in trunc_diffs if d["diff"])

    # 非 Git 目录安全返回空列表
    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    (plain_dir / "note.txt").write_text("hello\n", encoding="utf-8")
    plain_proj = await orch.register_project(plain_dir, name="Plain", template="default_4")
    plain_sess = await orch.create_session(plain_proj.project_id, title="Plain", requirement="hi")
    assert await orch.get_workspace_file_diffs(plain_sess.task_id) == []
