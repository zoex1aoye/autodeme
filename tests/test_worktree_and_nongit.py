"""测试：真实本地 Git Worktree 并行隔离与非 Git 路径重叠分片锁、备份回滚。"""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
from pathlib import Path

import pytest

from autodeme.compiler.compiler import PathGuard
from autodeme.workspace.isolation import (
    LocalBackupManager,
    PathOverlapLockManager,
    SessionTempManager,
    WorktreeError,
    WorktreeManager,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev")
    (repo / "modules/alpha").mkdir(parents=True)
    (repo / "modules/alpha/service.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")


async def test_git_worktree_parallel_diff_selective_commit_and_cleanup(tmp_path: Path) -> None:
    repo = tmp_path / "git_proj"
    _init_repo(repo)

    wm = WorktreeManager()
    wt1, wt2 = await asyncio.gather(
        wm.create_worktree(repo, "task-a"),
        wm.create_worktree(repo, "task-b"),
    )

    assert wt1.branch_name == "autodeme/task-a"
    assert wt2.branch_name == "autodeme/task-b"
    assert Path(wt1.worktree_path).exists()
    assert Path(wt2.worktree_path).exists()

    # 主仓库不应因 .autodeme/worktrees 产生脏状态
    assert _git(repo, "status", "--porcelain") == ""

    # 在 wt1 中修改声明文件，并故意制造一个未声明的临时文件
    wt1_path = Path(wt1.worktree_path)
    (wt1_path / "modules/alpha/service.py").write_text("VALUE = 2\n", encoding="utf-8")
    (wt1_path / "modules/beta").mkdir(parents=True)
    (wt1_path / "modules/beta/new_file.py").write_text("NEW = True\n", encoding="utf-8")
    (wt1_path / "undeclared_scratch.txt").write_text("DO NOT COMMIT\n", encoding="utf-8")

    # wt2 独立修改，互不干扰
    wt2_path = Path(wt2.worktree_path)
    (wt2_path / "modules/alpha/service.py").write_text("VALUE = 99\n", encoding="utf-8")
    assert (wt1_path / "modules/alpha/service.py").read_text(encoding="utf-8") == "VALUE = 2\n"

    changed = await wm.list_changed_files(wt1_path)
    assert "modules/alpha/service.py" in changed
    assert "modules/beta/new_file.py" in changed
    assert "undeclared_scratch.txt" in changed

    diff_text = await wm.get_worktree_diff(wt1_path)
    assert "+VALUE = 2" in diff_text
    assert "+NEW = True" in diff_text

    # 只提交声明的 2 个文件，未声明的 undeclared_scratch.txt 绝不能被提交
    sha = await wm.commit_declared_files(
        wt1_path,
        ["modules/alpha/service.py", "modules/beta/new_file.py"],
        "feat: update alpha and add beta",
    )
    assert sha
    committed_files = _git(wt1_path, "show", "--pretty=", "--name-only", sha).splitlines()
    assert set(committed_files) == {"modules/alpha/service.py", "modules/beta/new_file.py"}
    assert "undeclared_scratch.txt" not in committed_files

    # 声明空列表必须拒绝
    with pytest.raises(WorktreeError):
        await wm.commit_declared_files(wt1_path, [], "empty")

    # 清理两个工作树与临时分支
    await wm.remove_worktree(repo, wt1.worktree_path, wt1.branch_name)
    await wm.remove_worktree(repo, wt2.worktree_path, wt2.branch_name)
    assert not wt1_path.exists()
    assert not wt2_path.exists()
    branches = _git(repo, "branch", "--list")
    assert "autodeme/task-a" not in branches
    assert "autodeme/task-b" not in branches


async def test_non_git_path_overlap_lock_parallel_and_mutex(tmp_path: Path) -> None:
    proj = tmp_path / "nongit"
    (proj / "modules/a").mkdir(parents=True)
    (proj / "modules/b").mkdir(parents=True)

    lock_mgr = PathOverlapLockManager()

    # 1. 不重叠路径应可真正并发进入临界区
    both_entered = asyncio.Event()
    entered_count = 0

    async def worker_disjoint(task_id: str, path: str) -> None:
        nonlocal entered_count
        async with lock_mgr.acquire(proj, task_id, [path]):
            entered_count += 1
            if entered_count == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2.0)

    await asyncio.gather(
        worker_disjoint("t1", "modules/a/service.py"),
        worker_disjoint("t2", "modules/b/service.py"),
    )
    assert both_entered.is_set()

    # 2. 重叠路径（父目录 vs 子文件）必须严格串行互斥
    events: list[str] = []

    async def worker_overlap_first() -> None:
        async with lock_mgr.acquire(proj, "t3", ["modules/a"]):
            events.append("t3_enter")
            await asyncio.sleep(0.05)
            events.append("t3_exit")

    async def worker_overlap_second() -> None:
        await asyncio.sleep(0.01)
        async with lock_mgr.acquire(proj, "t4", ["modules/a/service.py"]):
            events.append("t4_enter")
            events.append("t4_exit")

    await asyncio.gather(worker_overlap_first(), worker_overlap_second())
    assert events == ["t3_enter", "t3_exit", "t4_enter", "t4_exit"]


def test_non_git_local_backup_diff_and_rollback(tmp_path: Path) -> None:
    proj = tmp_path / "nongit_backup"
    (proj / "src").mkdir(parents=True)
    existing = proj / "src/app.py"
    existing.write_text("VERSION = '1.0'\n", encoding="utf-8")

    bm = LocalBackupManager()
    backup_dir = bm.backup_files(proj, "sess-bk-1", ["src/app.py", "src/new_mod/helper.py"])
    assert (backup_dir / "manifest.json").exists()

    # 模拟写入阶段修改旧文件并新建文件
    existing.write_text("VERSION = '2.0'\n", encoding="utf-8")
    new_file = proj / "src/new_mod/helper.py"
    new_file.parent.mkdir(parents=True, exist_ok=True)
    new_file.write_text("def help_me(): return 42\n", encoding="utf-8")

    diff_text = bm.generate_backup_diff(proj, backup_dir)
    assert "-VERSION = '1.0'" in diff_text
    assert "+VERSION = '2.0'" in diff_text
    assert "+def help_me(): return 42" in diff_text

    # 一键回滚：旧文件还原，新建文件删除
    restored = bm.rollback(proj, backup_dir)
    assert set(restored) == {"src/app.py", "src/new_mod/helper.py"}
    assert existing.read_text(encoding="utf-8") == "VERSION = '1.0'\n"
    assert not new_file.exists()


def test_session_temp_manager_and_default_path_guard_boundaries(tmp_path: Path) -> None:
    # 1. SessionTempManager 跨 OS 解析与安全清理
    temp_mgr = SessionTempManager()
    expected_root = Path(tempfile.gettempdir()).resolve() / "autodeme"
    assert temp_mgr.base_dir == expected_root

    sess_tmp = temp_mgr.ensure_temp_dir("sess-test-temp-01")
    try:
        assert sess_tmp.exists() and sess_tmp.is_dir()
        assert sess_tmp == (expected_root / "sess-test-temp-01").resolve()
        (sess_tmp / "scratch.txt").write_text("ok", encoding="utf-8")

        # 拒绝路径穿越 task_id
        with pytest.raises(ValueError):
            temp_mgr.ensure_temp_dir("../escape")

        # 2. 后台默认 PathGuard：允许项目内 + 会话临时目录写，拒绝项目外、.git/ 与只读快照
        proj = tmp_path / "workspace_proj"
        (proj / "src").mkdir(parents=True)
        (proj / ".git").mkdir(parents=True)
        (proj / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (proj / ".autodeme" / "snapshots" / "s1").mkdir(parents=True)
        outside = tmp_path / "outside_secret.txt"
        outside.write_text("secret", encoding="utf-8")

        guard = PathGuard(
            proj,
            allowed_write_paths=None,  # 未显式收窄 -> 默认允许项目工作区（["."]）+ 会话临时目录
            allowed_temp_roots=[sess_tmp],
        )

        # 允许项目内读写
        assert guard.check_write("src/app.py")[0] is True
        assert guard.check_read("src/app.py")[0] is True

        # 允许会话临时目录读写
        assert guard.check_write(sess_tmp / "build.tmp")[0] is True
        assert guard.check_read(sess_tmp / "scratch.txt")[0] is True

        # 拒绝项目外路径（既不在项目内也不在会话临时目录内）
        assert guard.check_write(outside)[0] is False
        assert guard.check_read(outside)[0] is False

        # 拒绝系统保护目录 .git/ 与 .autodeme/snapshots/
        ok_git, reason_git = guard.check_write(".git/config")
        assert ok_git is False
        assert ".git" in reason_git
        ok_snap, reason_snap = guard.check_write(".autodeme/snapshots/s1/rule.md")
        assert ok_snap is False
        assert "系统保护目录" in reason_snap

        # 显式只读节点（allowed_write_paths=[]）：拒绝写项目内与临时目录，但允许读
        ro_guard = PathGuard(
            proj,
            allowed_write_paths=[],
            allowed_temp_roots=[sess_tmp],
        )
        assert ro_guard.check_write("src/app.py")[0] is False
        assert ro_guard.check_write(sess_tmp / "build.tmp")[0] is False
        assert ro_guard.check_read("src/app.py")[0] is True
        assert ro_guard.check_read(sess_tmp / "scratch.txt")[0] is True
    finally:
        temp_mgr.cleanup_temp_dir("sess-test-temp-01")
        assert not sess_tmp.exists()


async def test_strategy_a_isolated_worktree_and_safe_merge(tmp_path: Path) -> None:
    repo = tmp_path / "strategy_a_repo"
    _init_repo(repo)
    wm = WorktreeManager()

    current = await wm.get_current_branch(repo)
    assert current is not None
    branches = await wm.list_local_branches(repo)
    assert current in branches

    # 策略 A：目标分支已被主目录检出，使用临时分支创建独立 worktree（避免 already checked out）
    wt = await wm.create_worktree(
        repo,
        "task-strat-a",
        base_ref=current,
        branch_name="autodeme/wt-task-strat-a",
    )
    assert wt.branch_name == "autodeme/wt-task-strat-a"
    wt_path = Path(wt.worktree_path)
    (wt_path / "modules/alpha/service.py").write_text("VALUE = 42\n", encoding="utf-8")
    await wm.commit_declared_files(
        wt_path,
        ["modules/alpha/service.py"],
        "feat(alpha): update value to 42",
    )

    # 1. 主目录存在未提交改动时，merge_branch_into_target 必须安全返回 dirty，绝不覆写工作区
    dirty_file = repo / "dirty_user.txt"
    dirty_file.write_text("user uncommitted work\n", encoding="utf-8")
    dirty_res = await wm.merge_branch_into_target(repo, wt.branch_name, current)
    assert dirty_res.ok is False
    assert dirty_res.mode == "dirty"
    assert (repo / "modules/alpha/service.py").read_text(encoding="utf-8") == "VALUE = 1\n"

    # 2. 清理脏文件后，应成功 fast-forward 合入目标分支
    dirty_file.unlink()
    ok_res = await wm.merge_branch_into_target(repo, wt.branch_name, current)
    assert ok_res.ok is True
    assert ok_res.mode == "ff"
    assert ok_res.commit_hash is not None
    assert (repo / "modules/alpha/service.py").read_text(encoding="utf-8") == "VALUE = 42\n"

    await wm.remove_worktree(repo, wt.worktree_path, wt.branch_name)


async def test_worktree_symlinks_node_modules_and_preserves_on_remove(tmp_path: Path) -> None:
    repo = tmp_path / "js_repo"
    _init_repo(repo)

    # 模拟主仓库已安装的 node_modules 与 .venv 依赖目录
    nm_pkg = repo / "node_modules" / "demo-pkg"
    nm_pkg.mkdir(parents=True)
    nm_file = nm_pkg / "index.js"
    nm_file.write_text("module.exports = 42;\n", encoding="utf-8")

    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_marker = venv_bin / "marker"
    venv_marker.write_text("venv-ok\n", encoding="utf-8")

    wm = WorktreeManager()
    wt = await wm.create_worktree(repo, "task-deps")
    wt_path = Path(wt.worktree_path)

    wt_nm = wt_path / "node_modules"
    wt_venv = wt_path / ".venv"
    assert wt_nm.is_symlink()
    assert wt_venv.is_symlink()
    assert wt_nm.resolve() == (repo / "node_modules").resolve()
    assert wt_venv.resolve() == (repo / ".venv").resolve()
    assert (wt_nm / "demo-pkg" / "index.js").read_text(encoding="utf-8") == "module.exports = 42;\n"

    # 共享依赖软链不能污染 git status 或 list_changed_files
    assert _git(wt_path, "status", "--porcelain") == ""
    assert await wm.list_changed_files(wt_path) == []

    # 删除 worktree 时绝不能误删主仓库真实 node_modules 或 .venv
    await wm.remove_worktree(repo, wt.worktree_path, wt.branch_name)
    assert not wt_path.exists()
    assert nm_file.exists()
    assert nm_file.read_text(encoding="utf-8") == "module.exports = 42;\n"
    assert venv_marker.exists()
    assert venv_marker.read_text(encoding="utf-8") == "venv-ok\n"
