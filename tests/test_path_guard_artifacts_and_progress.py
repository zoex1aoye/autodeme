"""PathGuard 精确产物文件放行与 ProgressEvent 脱敏/容错单元测试。"""

from __future__ import annotations

from pathlib import Path

from autodeme.compiler.compiler import CompiledNodeRequest, PathGuard
from autodeme.sdk_adapter.adapter import CodeBuddyRunner, FakeRunner, NodeRunOutput, ProgressEvent


def test_path_guard_allows_only_declared_artifact_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()
    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()

    design_md = artifact_dir / "design.md"
    sibling_md = artifact_dir / "notes.md"
    repo_file = repo / "app.py"
    temp_file = temp_dir / "scratch.txt"

    guard = PathGuard(
        repo,
        allowed_write_paths=[],
        allowed_temp_roots=[temp_dir],
        allowed_artifact_files=[design_md],
    )

    ok_design, resolved = guard.check_write(design_md)
    assert ok_design is True
    assert Path(resolved) == design_md.resolve(strict=False)

    ok_sibling, _ = guard.check_write(sibling_md)
    assert ok_sibling is False

    ok_repo, _ = guard.check_write(repo_file)
    assert ok_repo is False

    ok_temp, _ = guard.check_write(temp_file)
    assert ok_temp is False


def test_path_guard_blocks_protected_and_readonly_even_if_in_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_config = repo / ".git" / "config"
    git_config.parent.mkdir(parents=True)
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir()
    snap_file = snap_dir / "rule.md"
    repo_snap_file = repo / ".autodeme" / "snapshots" / "s1.md"

    guard = PathGuard(
        repo,
        allowed_write_paths=[],
        allowed_read_roots=[snap_dir],
        allowed_artifact_files=[git_config, snap_file, repo_snap_file],
    )

    ok_git, reason_git = guard.check_write(git_config)
    assert ok_git is False
    assert ".git" in reason_git

    ok_snap, reason_snap = guard.check_write(snap_file)
    assert ok_snap is False
    assert "只读快照" in reason_snap

    ok_repo_snap, reason_repo_snap = guard.check_write(repo_snap_file)
    assert ok_repo_snap is False
    assert ".autodeme/snapshots" in reason_repo_snap


def test_progress_event_redaction_and_callback_safety() -> None:
    events: list[ProgressEvent] = []
    runner = CodeBuddyRunner(progress_callback=events.append)

    runner._emit_progress(
        "design",
        "assistant",
        "x" * 200,
        max_message_len=120,
    )
    runner._emit_progress(
        "design",
        "blocked_write",
        "Write:/tmp/a",
        detail="Authorization: Bearer super-secret-token",
    )
    runner._emit_progress(
        "design",
        "error",
        "api_key=sk-123456 failed",
    )
    runner._emit_progress(
        "design",
        "tool_use",
        "auth_token=tok-abc",
    )
    runner._emit_progress(
        "design",
        "result",
        "is_error=False num_turns=3",
        turn=3,
    )

    assert len(events) == 5
    assert events[0].kind == "assistant"
    assert len(events[0].message) == 120
    assert events[1].kind == "blocked_write"
    assert events[1].detail == "[REDACTED]"
    assert events[2].message == "[REDACTED]"
    assert events[3].message == "[REDACTED]"
    assert events[4].kind == "result"
    assert events[4].turn == 3

    def _boom(_event: ProgressEvent) -> None:
        raise RuntimeError("callback crashed")

    runner.set_progress_callback(_boom)
    # 回调抛异常绝不向外传播
    runner._emit_progress("design", "tool_use", "Read")


async def test_fake_runner_forwards_allowed_artifact_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    artifact = tmp_path / "artifacts" / "plan.md"

    def _handler(_req: CompiledNodeRequest, guard: PathGuard) -> NodeRunOutput:
        ok_art, _ = guard.check_write(artifact)
        ok_other, _ = guard.check_write(repo / "src.py")
        assert ok_art is True
        assert ok_other is False
        return NodeRunOutput(ok=True, summary="ok")

    runner = FakeRunner(_handler)
    req = CompiledNodeRequest(
        node_id="design",
        cwd=str(repo),
        model="auto",
        system_prompt="sys",
        task_prompt="task",
        tools=["Write"],
        allowed_tools=[],
        disallowed_tools=[],
        permission_mode="default",
        max_turns=3,
        allowed_write_paths=[],
        allowed_artifact_files=[str(artifact)],
        forbidden_paths=[],
    )
    out = await runner.run_node(req)
    assert out.ok is True
