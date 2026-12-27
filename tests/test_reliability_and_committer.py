"""核心可靠性测试：进程组超时、Commit 安全闸门、Rebase 闭环、暂停/取消/小修/回退与串行锁。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path

import pytest

from autodeme.compiler.compiler import CompiledNodeRequest, NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    BranchStrategy,
    GateCheckResult,
    PlanIR,
    Receipt,
    TaskStatus,
)
from autodeme.sdk_adapter.adapter import NodeRunOutput
from autodeme.workflow.machine import OrchestratorService
from autodeme.workspace.git_safety import (
    check_staged_commit_safety,
    run_command_in_process_group,
)
from autodeme.workspace.isolation import WorktreeManager


def _git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@autodeme.local")
    _git(repo, "config", "user.name", "Autodeme Test")
    (repo / "app.py").write_text("line1 = 'base'\nline2 = 'v1'\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "chore: init")


def _init_repo_with_bare_remote(tmp_path: Path) -> tuple[Path, Path, Path]:
    """创建 bare remote、主仓库与另一个模拟并发协作者的 clone。"""
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True)

    main_repo = tmp_path / "repo"
    _init_git_repo(main_repo)
    _git(main_repo, "remote", "add", "origin", str(bare))
    _git(main_repo, "push", "-u", "origin", "main")

    peer_repo = tmp_path / "peer"
    subprocess.run(["git", "clone", str(bare), str(peer_repo)], check=True)
    _git(peer_repo, "config", "user.email", "peer@autodeme.local")
    _git(peer_repo, "config", "user.name", "Peer Dev")
    return bare, main_repo, peer_repo


class _CallbackFakeRunner:
    """支持按节点 ID 或回调自定义行为的离线 Runner。"""

    def __init__(self, handler=None) -> None:
        self.handler = handler
        self.requests: list[CompiledNodeRequest] = []

    async def run_node(self, request: CompiledNodeRequest) -> NodeRunOutput:
        self.requests.append(request)
        if self.handler is not None:
            return await self.handler(request)
        return NodeRunOutput(
            ok=True,
            summary="ok",
            session_id=f"fake-{len(self.requests)}",
            raw_log="fake log",
        )


def _make_orchestrator(tmp_path: Path, runner: _CallbackFakeRunner) -> OrchestratorService:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    compiler = NodeCompiler()
    return OrchestratorService(ledger=ledger, compiler=compiler, runner=runner)


# ------------------------------------------------------------------
# 1. 进程组级安全子进程超时清理
# ------------------------------------------------------------------


async def test_run_command_in_process_group_kills_children_on_timeout(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    script = (
        "import os, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    with pytest.raises(TimeoutError):
        await run_command_in_process_group(
            ["python3", "-c", script],
            cwd=tmp_path,
            timeout_s=0.6,
        )

    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    # 等待内核回收 SIGTERM/SIGKILL
    await asyncio.sleep(0.2)
    alive = True
    try:
        os.kill(child_pid, 0)
    except ProcessLookupError:
        alive = False
    assert not alive, f"超时后孤儿孙进程 {child_pid} 仍存活"


# ------------------------------------------------------------------
# 2. Commit 前物理安全闸门
# ------------------------------------------------------------------


async def test_commit_safety_blocks_sensitive_and_allows_env_example(tmp_path: Path) -> None:
    repo = tmp_path / "sec_repo"
    _init_git_repo(repo)

    # 放行 .env.example
    (repo / ".env.example").write_text("API_KEY=your_key_here\n", encoding="utf-8")
    _git(repo, "add", ".env.example")
    rep_ok = await check_staged_commit_safety(repo)
    assert rep_ok.passed, rep_ok.summary

    # 拦截 .env / *.key / node_modules/ / dist/
    for bad_rel in (".env", "certs/server.key", "node_modules/pkg/index.js", "dist/bundle.js"):
        _git(repo, "reset")
        target = repo / bad_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("dummy\n", encoding="utf-8")
        _git(repo, "add", "-f", bad_rel)
        rep_bad = await check_staged_commit_safety(repo)
        assert not rep_bad.passed, f"应拦截 {bad_rel}"
        assert any(bad_rel in item for item in rep_bad.blocked_paths)


async def test_commit_safety_blocks_oversized_file_count(tmp_path: Path) -> None:
    repo = tmp_path / "big_repo"
    _init_git_repo(repo)

    for idx in range(5):
        (repo / f"f_{idx}.txt").write_text(f"data {idx}\n", encoding="utf-8")
    _git(repo, "add", ".")
    rep = await check_staged_commit_safety(repo, max_files=3)
    assert not rep.passed
    assert rep.oversized_reason is not None


async def test_commit_safety_blocks_regex_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 强制走正则扫描分支，验证离线无 gitleaks 环境下也能拦截私钥与 Token
    monkeypatch.setattr("autodeme.workspace.git_safety.shutil.which", lambda _name: None)
    repo = tmp_path / "secret_repo"
    _init_git_repo(repo)

    fake_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5"
    (repo / "config.py").write_text(f'TOKEN = "{fake_token}"\n', encoding="utf-8")
    _git(repo, "add", "config.py")
    rep = await check_staged_commit_safety(repo)
    assert not rep.passed
    assert rep.scanner == "regex"
    assert rep.secret_findings


# ------------------------------------------------------------------
# 3. 本地 bare remote：Rebase 无冲突 / 冲突自动解 / 冲突未解 abort
# ------------------------------------------------------------------


async def test_git_committer_rebase_clean_reruns_gates_and_pushes(tmp_path: Path) -> None:
    bare, main_repo, peer_repo = _init_repo_with_bare_remote(tmp_path)
    runner = _CallbackFakeRunner()
    svc = _make_orchestrator(tmp_path, runner)
    await svc.ledger.init()

    proj = await svc.register_project(main_repo, template="default_4")
    sess = await svc.create_session(
        proj.project_id,
        title="rebase clean test",
        plan=PlanIR(requirement="新增 feature.py", target_files=["feature.py"]),
    )
    sess = await svc.update_session_branch_config(
        sess.task_id,
        branch_strategy=BranchStrategy.MERGE_INTO_EXISTING,
        target_branch="main",
    )

    wt_info = await svc.worktree_manager.create_worktree(
        main_repo, sess.task_id, base_ref="main", branch_name=f"autodeme/wt-{sess.task_id}"
    )
    wt_path = Path(wt_info.worktree_path)
    (wt_path / "feature.py").write_text("VALUE = 42\n", encoding="utf-8")
    await svc.ledger.update_task(
        sess.task_id,
        worktree_path=str(wt_path),
        branch_name=wt_info.branch_name,
        status=TaskStatus.AWAITING_APPROVAL,
    )

    # 模拟远端先行合入另一个不冲突的提交
    (peer_repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(peer_repo, "add", "other.py")
    _git(peer_repo, "commit", "-m", "feat: peer update")
    _git(peer_repo, "push", "origin", "main")

    gate_calls = 0

    def _verify_gate(snap):
        nonlocal gate_calls
        gate_calls += 1
        cwd = Path(snap.execution_cwd or snap.project_root)
        assert (cwd / "other.py").exists(), "gate 必须在 rebase 后的工作区上运行"
        return GateCheckResult(name="post_rebase_gate", passed=True, summary="通过")

    done = await svc.authorize_git_commit(
        sess.task_id,
        "feat: add feature",
        push=True,
        gates=[_verify_gate],
    )
    assert done.status == TaskStatus.DONE, done.error_message
    assert gate_calls >= 1, "发生 rebase 后必须重跑验收闸门"
    remote_files = _git(bare, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "feature.py" in remote_files
    assert "other.py" in remote_files


async def test_git_committer_resolves_conflict_and_reruns_gate(tmp_path: Path) -> None:
    bare, main_repo, peer_repo = _init_repo_with_bare_remote(tmp_path)

    async def _resolve_handler(req: CompiledNodeRequest) -> NodeRunOutput:
        if req.node_id == "git_committer_conflict":
            # 模拟专职代理解决冲突并移除冲突标记
            assert req.tools == ["Read", "Edit"]
            target = Path(req.cwd) / "app.py"
            target.write_text("line1 = 'base'\nline2 = 'peer+ours'\n", encoding="utf-8")
            return NodeRunOutput(
                ok=True,
                summary="已合并 app.py 冲突",
                session_id="committer-sess-1",
                modified_files=["app.py"],
                raw_log="resolved",
            )
        return NodeRunOutput(ok=True, summary="ok")

    runner = _CallbackFakeRunner(_resolve_handler)
    svc = _make_orchestrator(tmp_path, runner)
    await svc.ledger.init()

    proj = await svc.register_project(main_repo, template="default_4")
    sess = await svc.create_session(
        proj.project_id,
        title="rebase conflict resolved",
        plan=PlanIR(requirement="更新 app.py", target_files=["app.py"]),
    )
    sess = await svc.update_session_branch_config(
        sess.task_id,
        branch_strategy=BranchStrategy.MERGE_INTO_EXISTING,
        target_branch="main",
    )
    wt_info = await svc.worktree_manager.create_worktree(
        main_repo, sess.task_id, base_ref="main", branch_name=f"autodeme/wt-{sess.task_id}"
    )
    wt_path = Path(wt_info.worktree_path)
    (wt_path / "app.py").write_text("line1 = 'base'\nline2 = 'ours'\n", encoding="utf-8")
    await svc.ledger.update_task(
        sess.task_id,
        worktree_path=str(wt_path),
        branch_name=wt_info.branch_name,
        status=TaskStatus.AWAITING_APPROVAL,
    )

    # 制造同文件同行冲突
    (peer_repo / "app.py").write_text("line1 = 'base'\nline2 = 'peer'\n", encoding="utf-8")
    _git(peer_repo, "add", "app.py")
    _git(peer_repo, "commit", "-m", "fix: peer line2")
    _git(peer_repo, "push", "origin", "main")

    gate_ran = False

    def _gate(snap):
        nonlocal gate_ran
        gate_ran = True
        text = (Path(snap.execution_cwd or snap.project_root) / "app.py").read_text(
            encoding="utf-8"
        )
        return GateCheckResult(name="conflict_gate", passed="peer+ours" in text, summary=text)

    res = await svc.authorize_git_commit(
        sess.task_id,
        "fix: ours line2",
        push=True,
        gates=[_gate],
    )
    assert res.status == TaskStatus.DONE, res.error_message
    assert gate_ran
    assert "peer+ours" in _git(bare, "show", "main:app.py")


async def test_git_committer_unresolved_conflict_aborts_and_waits(tmp_path: Path) -> None:
    _bare, main_repo, peer_repo = _init_repo_with_bare_remote(tmp_path)

    async def _fail_handler(req: CompiledNodeRequest) -> NodeRunOutput:
        if req.node_id == "git_committer_conflict":
            return NodeRunOutput(
                ok=False,
                summary="无法自动裁决业务冲突",
                error="业务冲突需人工介入",
                raw_log="cannot resolve",
            )
        return NodeRunOutput(ok=True, summary="ok")

    runner = _CallbackFakeRunner(_fail_handler)
    svc = _make_orchestrator(tmp_path, runner)
    await svc.ledger.init()

    proj = await svc.register_project(main_repo, template="default_4")
    sess = await svc.create_session(
        proj.project_id,
        title="rebase conflict unresolved",
        plan=PlanIR(requirement="更新 app.py", target_files=["app.py"]),
    )
    sess = await svc.update_session_branch_config(
        sess.task_id,
        branch_strategy=BranchStrategy.MERGE_INTO_EXISTING,
        target_branch="main",
    )
    wt_info = await svc.worktree_manager.create_worktree(
        main_repo, sess.task_id, base_ref="main", branch_name=f"autodeme/wt-{sess.task_id}"
    )
    wt_path = Path(wt_info.worktree_path)
    (wt_path / "app.py").write_text("line1 = 'base'\nline2 = 'ours'\n", encoding="utf-8")
    await svc.ledger.update_task(
        sess.task_id,
        worktree_path=str(wt_path),
        branch_name=wt_info.branch_name,
        status=TaskStatus.AWAITING_APPROVAL,
    )

    (peer_repo / "app.py").write_text("line1 = 'base'\nline2 = 'peer'\n", encoding="utf-8")
    _git(peer_repo, "add", "app.py")
    _git(peer_repo, "commit", "-m", "fix: peer line2")
    _git(peer_repo, "push", "origin", "main")

    res = await svc.authorize_git_commit(sess.task_id, "fix: ours line2", push=True)
    assert res.status == TaskStatus.WAITING_INPUT
    assert "abort" in (res.error_message or "")
    # 确认 rebase 已被彻底 abort，没有残留 unmerged 文件
    conflicts = await WorktreeManager().list_conflict_files(wt_path)
    assert conflicts == []


# ------------------------------------------------------------------
# 4. 启动重启对账、暂停/取消/恢复、原地小修、回退上游重做
# ------------------------------------------------------------------


async def test_reconcile_interrupted_tasks_pauses_inflight_sessions(tmp_path: Path) -> None:
    repo = tmp_path / "rec_repo"
    _init_git_repo(repo)
    svc = _make_orchestrator(tmp_path, _CallbackFakeRunner())
    await svc.ledger.init()

    proj = await svc.register_project(repo, template="default_4")
    s1 = await svc.create_session(proj.project_id, title="s1")
    s2 = await svc.create_session(proj.project_id, title="s2")
    await svc.ledger.update_task(s1.task_id, status=TaskStatus.IMPLEMENTING)
    await svc.ledger.update_task(s2.task_id, status=TaskStatus.DONE)

    reconciled = await svc.reconcile_on_startup()
    assert [t.task_id for t in reconciled] == [s1.task_id]

    fresh1 = await svc.get_session(s1.task_id)
    assert fresh1.status == TaskStatus.PAUSED
    assert any(r.kind == "pause" for r in fresh1.receipts)

    fresh2 = await svc.get_session(s2.task_id)
    assert fresh2.status == TaskStatus.DONE


async def test_pause_resume_cancel_and_patch_turn(tmp_path: Path) -> None:
    repo = tmp_path / "ctrl_repo"
    _init_git_repo(repo)

    async def _patch_handler(req: CompiledNodeRequest) -> NodeRunOutput:
        if req.node_id.startswith("patch_"):
            (Path(req.cwd) / "app.py").write_text(
                "line1 = 'base'\nline2 = 'patched'\n", encoding="utf-8"
            )
            return NodeRunOutput(
                ok=True,
                summary="已完成原地小修",
                modified_files=["app.py"],
                session_id="patch-1",
            )
        return NodeRunOutput(ok=True, summary="done", session_id="impl-1")

    svc = _make_orchestrator(tmp_path, _CallbackFakeRunner(_patch_handler))
    await svc.ledger.init()

    proj = await svc.register_project(repo, template="default_4")
    sess = await svc.create_session(
        proj.project_id,
        title="ctrl flow",
        plan=PlanIR(requirement="修改 app.py", target_files=["app.py"]),
    )
    sess = await svc.freeze_and_advance(sess.task_id)  # req -> plan
    sess = await svc.freeze_and_advance(sess.task_id, auto_run_verify=False)  # plan -> implement
    orig_stage_idx = sess.current_stage_index
    assert sess.worktree_path is not None

    # 暂停 & 恢复（保留 worktree）
    paused = await svc.pause_session(sess.task_id, reason="临时暂停")
    assert paused.status == TaskStatus.PAUSED
    assert Path(paused.worktree_path or "").exists()
    assert any(r.kind == "pause" for r in paused.receipts)

    resumed = await svc.resume_session(sess.task_id)
    assert resumed.status == TaskStatus.FROZEN

    # 原地小修：不改阶段索引，patch_count +1，重跑闸门
    patched = await svc.apply_patch_turn(
        sess.task_id,
        "把 line2 改为 patched",
        gates=[
            lambda snap: GateCheckResult(
                name="patch_check",
                passed="patched"
                in (Path(snap.execution_cwd or snap.project_root) / "app.py").read_text(
                    encoding="utf-8"
                ),
                summary="ok",
            )
        ],
    )
    assert patched.current_stage_index == orig_stage_idx
    assert patched.patch_count == 1
    assert patched.status == TaskStatus.AWAITING_APPROVAL
    assert any(r.kind == "patch" for r in patched.receipts)

    # 取消会话（默认保留 worktree）
    cancelled = await svc.cancel_session(sess.task_id, reason="终止实验", cleanup_worktree=False)
    assert cancelled.status == TaskStatus.CANCELLED
    assert any(r.kind == "cancel" for r in cancelled.receipts)
    assert Path(cancelled.worktree_path or "").exists()


async def test_rewind_to_stage_keep_and_reset_with_archive_ref(tmp_path: Path) -> None:
    repo = tmp_path / "rewind_repo"
    _init_git_repo(repo)
    svc = _make_orchestrator(tmp_path, _CallbackFakeRunner())
    await svc.ledger.init()

    proj = await svc.register_project(repo, template="default_4")
    sess = await svc.create_session(
        proj.project_id,
        title="rewind flow",
        plan=PlanIR(requirement="迭代 app.py", target_files=["app.py"]),
    )
    sess = await svc.freeze_and_advance(sess.task_id)  # req -> plan
    sess = await svc.freeze_and_advance(sess.task_id, auto_run_verify=False)  # plan -> implement
    assert sess.worktree_path is not None
    wt_path = Path(sess.worktree_path)
    (wt_path / "app.py").write_text("line1 = 'base'\nline2 = 'rev1-wip'\n", encoding="utf-8")

    # 第一次回退：keep_changes 保留工作区代码
    rewound_keep = await svc.rewind_to_stage(
        sess.task_id, "plan", reason="调整方案细节", worktree_policy="keep_changes"
    )
    assert rewound_keep.current_revision == 2
    assert rewound_keep.plan.version == 2
    assert rewound_keep.current_stage is not None and rewound_keep.current_stage.id == "plan"
    assert rewound_keep.artifacts["req"].frozen is True
    assert rewound_keep.artifacts["plan"].status == "draft"
    assert rewound_keep.artifacts["plan"].frozen is False
    assert rewound_keep.artifacts["implement"].status == "stale"
    assert rewound_keep.artifacts["implement"].frozen is False
    assert len(rewound_keep.artifact_history) >= 2
    assert len(rewound_keep.snapshot_history) == 1
    assert "rev1-wip" in (wt_path / "app.py").read_text(encoding="utf-8")

    # 第二次回退：reset_to_base 先创建隐藏归档 ref 再重置
    rewound_reset = await svc.rewind_to_stage(
        sess.task_id, "plan", reason="推倒重来", worktree_policy="reset_to_base"
    )
    assert rewound_reset.current_revision == 3
    archive_ref = f"refs/autodeme/archive/{sess.task_id}-rev-2"
    refs_out = _git(repo, "show-ref", archive_ref)
    assert archive_ref in refs_out
    assert "line2 = 'v1'" in (wt_path / "app.py").read_text(encoding="utf-8")


# ------------------------------------------------------------------
# 5. Per-Repo Merge Lock 串行保护
# ------------------------------------------------------------------


async def test_per_repo_merge_lock_serializes_commits(tmp_path: Path) -> None:
    repo = tmp_path / "lock_repo"
    _init_git_repo(repo)
    svc = _make_orchestrator(tmp_path, _CallbackFakeRunner())
    await svc.ledger.init()

    proj = await svc.register_project(repo, template="default_4")
    s1 = await svc.create_session(
        proj.project_id,
        title="s1",
        plan=PlanIR(requirement="a.py", target_files=["a.py"]),
    )
    s2 = await svc.create_session(
        proj.project_id,
        title="s2",
        plan=PlanIR(requirement="b.py", target_files=["b.py"]),
    )
    wt1 = await svc.worktree_manager.create_worktree(repo, s1.task_id)
    wt2 = await svc.worktree_manager.create_worktree(repo, s2.task_id)
    (Path(wt1.worktree_path) / "a.py").write_text("A = 1\n", encoding="utf-8")
    (Path(wt2.worktree_path) / "b.py").write_text("B = 2\n", encoding="utf-8")
    await svc.ledger.update_task(
        s1.task_id, worktree_path=wt1.worktree_path, branch_name=wt1.branch_name
    )
    await svc.ledger.update_task(
        s2.task_id, worktree_path=wt2.worktree_path, branch_name=wt2.branch_name
    )

    events: list[tuple[str, str, float]] = []
    orig_commit = svc.worktree_manager.commit_declared_files

    async def _slow_commit(wt_path: str | Path, declared_files: list[str], message: str) -> str:
        events.append(("enter", message, time.monotonic()))
        await asyncio.sleep(0.15)
        sha = await orig_commit(wt_path, declared_files, message)
        events.append(("exit", message, time.monotonic()))
        return sha

    svc.worktree_manager.commit_declared_files = _slow_commit  # type: ignore[method-assign]

    r1, r2 = await asyncio.gather(
        svc.authorize_git_commit(s1.task_id, "feat: s1"),
        svc.authorize_git_commit(s2.task_id, "feat: s2"),
    )
    assert r1.status == TaskStatus.DONE
    assert r2.status == TaskStatus.DONE
    # 断言严格串行：第一个 exit 必须在第二个 enter 之前
    assert len(events) == 4
    assert events[0][0] == "enter"
    assert events[1][0] == "exit"
    assert events[2][0] == "enter"
    assert events[3][0] == "exit"
    assert events[1][1] == events[0][1]
    assert events[3][1] == events[2][1]
    assert events[2][2] >= events[1][2]
    # 确认Receipt兼容类型不误用
    assert all(isinstance(r, Receipt) for r in r1.receipts)
