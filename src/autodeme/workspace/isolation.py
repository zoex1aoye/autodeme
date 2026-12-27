"""工作区隔离器：Git 项目使用 git worktree；非 Git 项目降级为路径重叠分片锁 + 写前备份回滚。"""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from autodeme.assets.resolver import ensure_within_root
from autodeme.models import utc_now
from autodeme.workspace.git_safety import run_command_in_process_group


class WorktreeInfo(BaseModel):
    """Git Worktree 隔离工作区元信息。"""

    task_id: str
    project_root: str
    worktree_path: str
    branch_name: str
    base_ref: str = "HEAD"
    created_at: datetime = Field(default_factory=utc_now)


class WorktreeError(RuntimeError):
    """Git Worktree 操作异常。"""


class MergeResult(BaseModel):
    """将隔离 worktree 分支安全合入目标既定分支的结果。"""

    ok: bool
    mode: str  # "ff" | "merge" | "cherry_pick" | "conflict" | "dirty"
    message: str
    commit_hash: str | None = None


class RebaseResult(BaseModel):
    """Git Rebase 执行结果。"""

    ok: bool
    conflicts: list[str] = Field(default_factory=list)
    output: str = ""


class SessionTempManager:
    """跨操作系统会话专属临时目录管理器（自动适配 macOS / Linux / Windows）。"""

    def __init__(self, base_dir: str | Path | None = None) -> None:
        if base_dir is not None:
            self._base_dir = Path(base_dir).resolve(strict=False)
        else:
            self._base_dir = Path(tempfile.gettempdir()).resolve() / "autodeme"

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    def _safe_task_dir(self, task_id: str) -> Path:
        cleaned = task_id.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(f"非法的 task_id（拒绝构造临时目录）: {task_id!r}")
        target = (self._base_dir / cleaned).resolve(strict=False)
        base_resolved = self._base_dir.resolve(strict=False)
        try:
            target.relative_to(base_resolved)
        except ValueError as exc:
            raise ValueError(f"临时目录越界: {target}") from exc
        if target == base_resolved:
            raise ValueError("临时目录不能等于根目录")
        return target

    def get_temp_dir(self, task_id: str) -> Path:
        """返回会话专属临时目录解析路径（不主动创建）。"""
        return self._safe_task_dir(task_id)

    def ensure_temp_dir(self, task_id: str) -> Path:
        """创建并返回跨平台解析后的会话专属临时目录。"""
        target = self._safe_task_dir(task_id)
        target.mkdir(parents=True, exist_ok=True)
        return target.resolve()

    def cleanup_temp_dir(self, task_id: str) -> None:
        """安全清理会话专属临时目录（绝不影响其他会话或系统临时根）。"""
        target = self._safe_task_dir(task_id)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)


class WorktreeManager:
    """Git 项目并行隔离管理器（基于原生 git worktree）。"""

    _SHARED_DEP_DIRS: tuple[str, ...] = ("node_modules", ".venv")

    async def _run_git(
        self,
        repo_path: str | Path,
        *args: str,
        timeout_s: float = 120.0,
        env: dict[str, str] | None = None,
    ) -> tuple[int, str, str]:
        cwd = Path(repo_path)
        return await run_command_in_process_group(
            ["git", "-C", str(cwd), *args],
            cwd=cwd,
            timeout_s=timeout_s,
            env=env,
        )

    async def _ensure_exclude_patterns(self, project_root: Path, patterns: list[str]) -> None:
        """将内部目录与共享依赖软链名写入 .git/info/exclude，确保不污染 git status 与提交。"""
        rc, out, _ = await self._run_git(project_root, "rev-parse", "--git-common-dir")
        if rc != 0 or not out.strip():
            return
        git_dir = Path(out.strip())
        if not git_dir.is_absolute():
            git_dir = (project_root / git_dir).resolve()
        exclude_file = git_dir / "info" / "exclude"
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
        lines = {line.strip() for line in existing.splitlines()}
        missing = [p for p in patterns if p not in lines]
        if not missing:
            return
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        exclude_file.write_text(
            f"{existing}{prefix}" + "\n".join(missing) + "\n",
            encoding="utf-8",
        )

    async def _ensure_exclude_autodeme(self, project_root: Path) -> None:
        """将 .autodeme/ 与 jdt.ls 元数据写入 .git/info/exclude，不污染仓库 .gitignore。"""
        await self._ensure_exclude_patterns(
            project_root,
            [".autodeme/", ".project", ".classpath", ".factorypath", ".settings/"],
        )

    async def list_local_branches(self, project_root: str | Path) -> list[str]:
        """返回仓库本地分支名称列表。"""
        root = Path(project_root).resolve(strict=True)
        rc, out, err = await self._run_git(root, "branch", "--format=%(refname:short)")
        if rc != 0:
            raise WorktreeError(f"读取本地分支列表失败: {err.strip()}")
        return [line.strip() for line in out.splitlines() if line.strip()]

    async def get_current_branch(self, project_root: str | Path) -> str | None:
        """返回主仓库当前检出的分支名称（游离 HEAD 时返回 None）。"""
        root = Path(project_root).resolve(strict=True)
        rc, out, _ = await self._run_git(root, "branch", "--show-current")
        if rc != 0:
            return None
        name = out.strip()
        return name or None

    async def create_worktree(
        self,
        project_root: str | Path,
        task_id: str,
        base_ref: str = "HEAD",
        branch_name: str | None = None,
    ) -> WorktreeInfo:
        """在 .autodeme/worktrees/<task_id> 创建独立工作树与分支。"""
        root = Path(project_root).resolve(strict=True)
        await self._ensure_exclude_autodeme(root)

        worktree_path = root / ".autodeme" / "worktrees" / task_id
        effective_branch = (branch_name or "").strip() or f"autodeme/{task_id}"
        worktree_path.parent.mkdir(parents=True, exist_ok=True)

        if worktree_path.exists():
            raise WorktreeError(f"工作树目录已存在: {worktree_path}")

        rc, _out, err = await self._run_git(
            root,
            "worktree",
            "add",
            "-b",
            effective_branch,
            str(worktree_path),
            base_ref,
        )
        if rc != 0:
            # 异常清理，不留脏目录
            if worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)
            await self._run_git(root, "worktree", "prune")
            raise WorktreeError(f"创建 git worktree 失败 ({task_id}): {err.strip()}")

        # 自动软链共享主仓库依赖目录（node_modules / .venv），并加入 exclude 避免污染 git status
        linked_deps: list[str] = []
        for dep_name in self._SHARED_DEP_DIRS:
            main_dep = root / dep_name
            wt_dep = worktree_path / dep_name
            if (
                main_dep.exists()
                and main_dep.is_dir()
                and not wt_dep.exists()
                and not wt_dep.is_symlink()
            ):
                os.symlink(str(main_dep.resolve()), str(wt_dep))
                linked_deps.append(dep_name)
        if linked_deps:
            await self._ensure_exclude_patterns(root, linked_deps)

        return WorktreeInfo(
            task_id=task_id,
            project_root=str(root),
            worktree_path=str(worktree_path.resolve()),
            branch_name=effective_branch,
            base_ref=base_ref,
        )

    async def merge_branch_into_target(
        self,
        project_root: str | Path,
        source_branch: str,
        target_branch: str,
    ) -> MergeResult:
        """策略 A：将隔离 worktree 分支安全合入既定目标分支（绝不强推或覆写脏工作区）。"""
        root = Path(project_root).resolve(strict=True)
        src = source_branch.strip()
        dst = target_branch.strip()
        if not src or not dst:
            return MergeResult(
                ok=False,
                mode="conflict",
                message="source_branch 与 target_branch 均不能为空",
            )

        current_branch = await self.get_current_branch(root)
        if current_branch == dst:
            # 1. 若主目录当前检出分支就是目标分支，先检查是否存在未提交改动
            rc_st, st_out, st_err = await self._run_git(root, "status", "--porcelain")
            if rc_st != 0:
                return MergeResult(
                    ok=False,
                    mode="dirty",
                    message=f"检查主目录工作区状态失败: {st_err.strip()}",
                )
            dirty_lines = [
                line
                for line in st_out.splitlines()
                if line.strip()
                and ".autodeme/" not in line
                and not line.strip().endswith(".autodeme")
            ]
            if dirty_lines:
                return MergeResult(
                    ok=False,
                    mode="dirty",
                    message=(
                        f"主目录当前检出分支 {dst} 存在未提交改动，已安全阻断合入"
                        f"（请先提交或 stash 后重试）。"
                    ),
                )

            # 2. 优先 fast-forward 合入
            rc_ff, _, _ = await self._run_git(root, "merge", "--ff-only", src)
            if rc_ff == 0:
                _, rev_out, _ = await self._run_git(root, "rev-parse", "--short", "HEAD")
                sha = rev_out.strip() or None
                return MergeResult(
                    ok=True,
                    mode="ff",
                    message=f"已 fast-forward 合入 {src} → {dst}",
                    commit_hash=sha,
                )

            # 3. 尝试无冲突自动 merge；一旦冲突立刻 abort
            rc_m, _, err_m = await self._run_git(root, "merge", "--no-edit", src)
            if rc_m == 0:
                _, rev_out, _ = await self._run_git(root, "rev-parse", "--short", "HEAD")
                sha = rev_out.strip() or None
                return MergeResult(
                    ok=True,
                    mode="ff",
                    message=f"已自动合并 {src} → {dst}",
                    commit_hash=sha,
                )

            await self._run_git(root, "merge", "--abort")
            return MergeResult(
                ok=False,
                mode="conflict",
                message=f"合入 {src} → {dst} 发生冲突，已执行 abort，请人工处理: {err_m.strip()}",
            )

        # 主目录未检出 target_branch：仅在严格 fast-forward 安全前提下更新分支引用
        rc_ref, _, _ = await self._run_git(
            root, "show-ref", "--verify", "--quiet", f"refs/heads/{dst}"
        )
        if rc_ref != 0:
            return MergeResult(
                ok=False,
                mode="conflict",
                message=f"本地不存在目标分支: {dst}",
            )

        rc_anc, _, _ = await self._run_git(root, "merge-base", "--is-ancestor", dst, src)
        if rc_anc != 0:
            return MergeResult(
                ok=False,
                mode="conflict",
                message=(
                    f"目标分支 {dst} 与临时分支 {src} 已分叉，无法安全 fast-forward 更新，"
                    "请切换至目标分支后手动合入。"
                ),
            )

        rc_fetch, _, err_fetch = await self._run_git(root, "fetch", ".", f"{src}:{dst}")
        if rc_fetch != 0:
            return MergeResult(
                ok=False,
                mode="conflict",
                message=f"fast-forward 更新目标分支 {dst} 失败: {err_fetch.strip()}",
            )

        _, rev_out, _ = await self._run_git(root, "rev-parse", "--short", f"refs/heads/{dst}")
        sha = rev_out.strip() or None
        return MergeResult(
            ok=True,
            mode="ff",
            message=f"已安全 fast-forward 更新分支 {src} → {dst}",
            commit_hash=sha,
        )

    async def list_changed_files(self, worktree_path: str | Path) -> list[str]:
        """列出工作树中已修改或新增的文件相对路径（过滤 .autodeme/）。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc, out, err = await self._run_git(wt, "status", "--porcelain", "-uall")
        if rc != 0:
            raise WorktreeError(f"读取 worktree 状态失败: {err.strip()}")

        changed: list[str] = []
        for raw_line in out.splitlines():
            if len(raw_line) < 4:
                continue
            path_part = raw_line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            if path_part.startswith('"') and path_part.endswith('"'):
                path_part = path_part[1:-1]
            if not path_part or path_part == ".autodeme" or path_part.startswith(".autodeme/"):
                continue
            if path_part not in changed:
                changed.append(path_part)
        return changed

    async def get_worktree_diff(self, worktree_path: str | Path) -> str:
        """获取工作树相对于 HEAD 的完整 Diff（同时包含未追踪新文件的 unified diff）。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc, tracked_diff, err = await self._run_git(wt, "diff", "HEAD")
        if rc != 0:
            raise WorktreeError(f"获取 worktree diff 失败: {err.strip()}")

        parts: list[str] = []
        if tracked_diff.strip():
            parts.append(tracked_diff.rstrip("\n"))

        # 补充未追踪新文件的 diff
        rc_untracked, untracked_out, _ = await self._run_git(
            wt, "ls-files", "--others", "--exclude-standard"
        )
        if rc_untracked == 0:
            for rel_str in sorted(
                line.strip() for line in untracked_out.splitlines() if line.strip()
            ):
                if rel_str == ".autodeme" or rel_str.startswith(".autodeme/"):
                    continue
                target = wt / rel_str
                if not target.is_file():
                    continue
                content = target.read_text(encoding="utf-8", errors="replace")
                udiff = "".join(
                    difflib.unified_diff(
                        [],
                        content.splitlines(keepends=True),
                        fromfile="/dev/null",
                        tofile=f"b/{rel_str}",
                    )
                )
                if udiff:
                    parts.append(udiff.rstrip("\n"))

        return "\n".join(parts) + ("\n" if parts else "")

    async def commit_declared_files(
        self,
        worktree_path: str | Path,
        declared_files: list[str],
        message: str,
    ) -> str:
        """仅 git add 任务声明的文件并提交（严禁 git add -A，严禁 git push）。"""
        if not declared_files:
            raise WorktreeError("declared_files 不能为空，拒绝提交")
        if not message.strip():
            raise WorktreeError("commit message 不能为空")

        wt = Path(worktree_path).resolve(strict=True)
        normalized_rels: list[str] = []
        for candidate in declared_files:
            resolved = ensure_within_root(wt, candidate)
            rel_posix = resolved.relative_to(wt).as_posix()
            if rel_posix == ".autodeme" or rel_posix.startswith(".autodeme/"):
                raise WorktreeError(f"禁止提交内部元目录文件: {rel_posix}")
            if rel_posix not in normalized_rels:
                normalized_rels.append(rel_posix)

        # 先清空可能残留的暂存区，确保只提交本次显式声明的文件
        await self._run_git(wt, "reset")

        # 仅将声明的文件加入暂存区
        rc_add, _, err_add = await self._run_git(wt, "add", "--", *normalized_rels)
        if rc_add != 0:
            raise WorktreeError(f"暂存声明文件失败: {err_add.strip()}")

        rc_staged, staged_out, _ = await self._run_git(wt, "diff", "--cached", "--name-only")
        if rc_staged != 0 or not staged_out.strip():
            raise WorktreeError("声明的文件没有可提交的变更")

        rc_commit, _, err_commit = await self._run_git(wt, "commit", "-m", message)
        if rc_commit != 0:
            raise WorktreeError(f"提交失败: {err_commit.strip()}")

        rc_rev, rev_out, _ = await self._run_git(wt, "rev-parse", "--short", "HEAD")
        if rc_rev != 0:
            raise WorktreeError("提交成功但读取 HEAD commit 失败")
        return rev_out.strip()

    async def remove_worktree(
        self,
        project_root: str | Path,
        worktree_path: str | Path,
        branch_name: str | None = None,
    ) -> None:
        """安全移除工作树及可选的临时任务分支。"""
        root = Path(project_root).resolve(strict=True)
        wt = Path(worktree_path).resolve(strict=False)

        # 先安全卸载共享依赖软链，确保绝不误删主仓库真实的 node_modules / .venv
        for dep_name in self._SHARED_DEP_DIRS:
            wt_dep = wt / dep_name
            if wt_dep.is_symlink():
                wt_dep.unlink(missing_ok=True)

        await self._run_git(root, "worktree", "remove", "--force", str(wt))
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        await self._run_git(root, "worktree", "prune")

        if branch_name:
            await self._run_git(root, "branch", "-D", branch_name)

    async def create_archive_ref(
        self,
        project_root: str | Path,
        task_id: str,
        revision: int,
        worktree_path: str | Path,
    ) -> str | None:
        """在重置前为当前 worktree 改动创建隐藏归档 ref，不修改当前分支历史。

        若工作区干净无改动（排除 .autodeme/），返回 None。
        """
        wt = Path(worktree_path).resolve(strict=True)
        root = Path(project_root).resolve(strict=True)
        changed = await self.list_changed_files(wt)
        if not changed:
            return None

        rc_head, head_out, err_head = await self._run_git(wt, "rev-parse", "HEAD")
        if rc_head != 0 or not head_out.strip():
            raise WorktreeError(f"读取 worktree HEAD 失败，无法创建归档 ref: {err_head.strip()}")
        parent_sha = head_out.strip()

        # 使用临时 GIT_INDEX_FILE 构建归档 tree，避免污染当前暂存区与分支历史
        fd, tmp_index_str = tempfile.mkstemp(prefix="autodeme-archive-idx-")
        os.close(fd)
        tmp_index = Path(tmp_index_str)
        try:
            rc_idx_path, idx_path_out, _ = await self._run_git(
                wt, "rev-parse", "--git-path", "index"
            )
            if rc_idx_path == 0 and idx_path_out.strip():
                orig_idx = Path(idx_path_out.strip())
                if not orig_idx.is_absolute():
                    orig_idx = (wt / orig_idx).resolve(strict=False)
                if orig_idx.exists():
                    shutil.copy2(orig_idx, tmp_index)
                else:
                    tmp_index.unlink(missing_ok=True)
            else:
                tmp_index.unlink(missing_ok=True)

            env = os.environ.copy()
            env["GIT_INDEX_FILE"] = str(tmp_index)

            rc_add, _, err_add = await self._run_git(wt, "add", "--", *changed, env=env)
            if rc_add != 0:
                raise WorktreeError(f"归档暂存改动失败: {err_add.strip()}")

            rc_tree, tree_out, err_tree = await self._run_git(wt, "write-tree", env=env)
            if rc_tree != 0 or not tree_out.strip():
                raise WorktreeError(f"构建归档 tree 失败: {err_tree.strip()}")
            tree_sha = tree_out.strip()

            rc_commit, commit_out, err_commit = await self._run_git(
                wt,
                "commit-tree",
                tree_sha,
                "-p",
                parent_sha,
                "-m",
                f"autodeme archive {task_id} rev-{revision}",
                env=env,
            )
            if rc_commit != 0 or not commit_out.strip():
                raise WorktreeError(f"构建归档 commit 失败: {err_commit.strip()}")
            archive_sha = commit_out.strip()

            ref_name = f"refs/autodeme/archive/{task_id}-rev-{revision}"
            rc_ref, _, err_ref = await self._run_git(root, "update-ref", ref_name, archive_sha)
            if rc_ref != 0:
                raise WorktreeError(f"写入归档 ref {ref_name} 失败: {err_ref.strip()}")
            return ref_name
        finally:
            tmp_index.unlink(missing_ok=True)

    async def reset_worktree_to_base(self, worktree_path: str | Path, base_ref: str) -> None:
        """将 worktree 重置到 base_ref 并清理未追踪临时改动（保留 .autodeme/）。"""
        wt = Path(worktree_path).resolve(strict=True)
        # 若处于 rebase/merge 状态先尝试清理
        await self.abort_rebase(wt)
        rc_reset, _, err_reset = await self._run_git(wt, "reset", "--hard", base_ref)
        if rc_reset != 0:
            raise WorktreeError(f"重置 worktree 到 {base_ref} 失败: {err_reset.strip()}")
        rc_clean, _, err_clean = await self._run_git(wt, "clean", "-fd", "-e", ".autodeme")
        if rc_clean != 0:
            raise WorktreeError(f"清理 worktree 未追踪文件失败: {err_clean.strip()}")

    async def has_remote(self, worktree_path: str | Path, remote: str = "origin") -> bool:
        """检测仓库是否配置了指定 remote。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc, out, _ = await self._run_git(wt, "remote")
        if rc != 0:
            return False
        return remote in {line.strip() for line in out.splitlines() if line.strip()}

    async def fetch_remote_branch(
        self,
        worktree_path: str | Path,
        remote: str = "origin",
        branch: str = "main",
    ) -> tuple[bool, str]:
        """从远端拉取指定分支最新引用。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc, out, err = await self._run_git(wt, "fetch", remote, branch)
        combined = "\n".join(part.strip() for part in (out, err) if part.strip())
        return rc == 0, combined

    async def list_conflict_files(self, worktree_path: str | Path) -> list[str]:
        """列出当前处于 unmerged 冲突状态的文件相对路径。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc, out, _ = await self._run_git(wt, "diff", "--name-only", "--diff-filter=U")
        if rc != 0:
            return []
        return [line.strip() for line in out.splitlines() if line.strip()]

    async def rebase_onto(self, worktree_path: str | Path, target_ref: str) -> RebaseResult:
        """将当前 worktree 分支 rebase 到目标引用上。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc, out, err = await self._run_git(wt, "rebase", target_ref)
        combined = "\n".join(part.strip() for part in (out, err) if part.strip())
        if rc == 0:
            return RebaseResult(ok=True, conflicts=[], output=combined)
        conflicts = await self.list_conflict_files(wt)
        return RebaseResult(ok=False, conflicts=conflicts, output=combined)

    async def continue_rebase(self, worktree_path: str | Path) -> RebaseResult:
        """在解决冲突后继续执行 rebase（跳过编辑器交互）。"""
        wt = Path(worktree_path).resolve(strict=True)
        env = os.environ.copy()
        env["GIT_EDITOR"] = "true"
        rc, out, err = await self._run_git(wt, "rebase", "--continue", env=env)
        combined = "\n".join(part.strip() for part in (out, err) if part.strip())
        if rc == 0:
            return RebaseResult(ok=True, conflicts=[], output=combined)
        conflicts = await self.list_conflict_files(wt)
        return RebaseResult(ok=False, conflicts=conflicts, output=combined)

    async def abort_rebase(self, worktree_path: str | Path) -> None:
        """安全中止正在进行的 rebase（若当前未在 rebase 中则静默跳过）。"""
        wt = Path(worktree_path).resolve(strict=True)
        rc_p1, out1, _ = await self._run_git(wt, "rev-parse", "--git-path", "rebase-merge")
        rc_p2, out2, _ = await self._run_git(wt, "rev-parse", "--git-path", "rebase-apply")
        in_rebase = False
        for rc_p, out_p in ((rc_p1, out1), (rc_p2, out2)):
            if rc_p == 0 and out_p.strip():
                p = Path(out_p.strip())
                if not p.is_absolute():
                    p = (wt / p).resolve(strict=False)
                if p.exists():
                    in_rebase = True
                    break
        if in_rebase:
            await self._run_git(wt, "rebase", "--abort")

    async def push_branch(
        self,
        worktree_path: str | Path,
        branch_name: str,
        *,
        remote: str = "origin",
    ) -> tuple[bool, str, bool]:
        """推送分支到远端（严禁 --force / --force-with-lease）。

        返回 `(ok, output, is_non_fast_forward)`。
        """
        wt = Path(worktree_path).resolve(strict=True)
        rc, out, err = await self._run_git(wt, "push", remote, branch_name)
        combined = "\n".join(part.strip() for part in (out, err) if part.strip())
        if rc == 0:
            return True, combined, False
        lowered = combined.lower()
        is_nff = any(
            token in lowered
            for token in (
                "non-fast-forward",
                "fetch first",
                "tip of your current branch is behind",
                "[rejected]",
            )
        )
        return False, combined, is_nff


class PathOverlapLockManager:
    """非 Git 项目写路径重叠分片锁：目录不重叠可并发，路径重叠自动排队互斥。"""

    def __init__(self) -> None:
        self._conditions: dict[str, asyncio.Condition] = {}
        self._active_scopes: dict[str, dict[str, list[Path]]] = {}

    def _get_state(self, project_root: str) -> tuple[asyncio.Condition, dict[str, list[Path]]]:
        cond = self._conditions.get(project_root)
        if cond is None:
            cond = asyncio.Condition()
            self._conditions[project_root] = cond
        active = self._active_scopes.setdefault(project_root, {})
        return cond, active

    @staticmethod
    def normalize_paths(project_root: Path, write_paths: list[str]) -> list[Path]:
        if not write_paths:
            return [project_root]
        return [ensure_within_root(project_root, p) for p in write_paths]

    @staticmethod
    def paths_overlap(paths_a: list[Path], paths_b: list[Path]) -> bool:
        """判断两组规范化路径是否存在相同或父子包含重叠。"""
        for pa in paths_a:
            for pb in paths_b:
                if pa == pb or pa.is_relative_to(pb) or pb.is_relative_to(pa):
                    return True
        return False

    @asynccontextmanager
    async def acquire(
        self,
        project_root: str | Path,
        task_id: str,
        write_paths: list[str],
    ) -> AsyncIterator[None]:
        """按写路径白名单申请非阻塞分片锁；仅当与活跃任务路径重叠时排队等待。"""
        root = Path(project_root).resolve(strict=True)
        root_key = str(root)
        norm_paths = self.normalize_paths(root, write_paths)
        cond, active = self._get_state(root_key)

        async with cond:
            while any(
                other_id != task_id and self.paths_overlap(norm_paths, other_paths)
                for other_id, other_paths in active.items()
            ):
                await cond.wait()
            active[task_id] = norm_paths

        try:
            yield
        finally:
            async with cond:
                active.pop(task_id, None)
                cond.notify_all()


class LocalBackupManager:
    """非 Git 项目写前备份与一键回滚管理器（支持基于 difflib 生成改动 Diff）。"""

    MANIFEST_FILENAME = "manifest.json"
    _SKIP_DIRS: frozenset[str] = frozenset(
        {".autodeme", ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
    )
    _MAX_DIR_SCAN_FILES: int = 500

    def _iter_directory_files(self, root: Path, directory: Path) -> list[Path]:
        collected: list[Path] = []

        def _walk(current: Path) -> None:
            if len(collected) >= self._MAX_DIR_SCAN_FILES:
                return
            try:
                children = sorted(current.iterdir(), key=lambda p: p.name)
            except OSError:
                return
            for child in children:
                if len(collected) >= self._MAX_DIR_SCAN_FILES:
                    return
                if child.is_symlink():
                    continue
                if child.is_dir():
                    if child.name in self._SKIP_DIRS:
                        continue
                    _walk(child)
                elif child.is_file():
                    try:
                        child.resolve().relative_to(root)
                    except ValueError:
                        continue
                    collected.append(child)

        _walk(directory)
        return collected

    def backup_files(
        self,
        project_root: str | Path,
        task_id: str,
        target_files: list[str],
    ) -> Path:
        """在写入前备份目标文件到 <project_root>/.autodeme/backups/<task_id>/。"""
        root = Path(project_root).resolve(strict=True)
        backup_dir = root / ".autodeme" / "backups" / task_id
        files_dir = backup_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=True)

        entries: list[dict[str, object]] = []
        seen: set[str] = set()

        for candidate in target_files:
            resolved = ensure_within_root(root, candidate)
            if resolved.exists() and resolved.is_dir():
                for file_path in self._iter_directory_files(root, resolved):
                    rel_posix = file_path.relative_to(root).as_posix()
                    if rel_posix in seen:
                        continue
                    seen.add(rel_posix)
                    dst = files_dir / rel_posix
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file_path, dst)
                    entries.append({"rel_path": rel_posix, "existed": True})
                continue

            rel_posix = resolved.relative_to(root).as_posix()
            if rel_posix in seen:
                continue
            seen.add(rel_posix)

            if resolved.exists() and resolved.is_file():
                dst = files_dir / rel_posix
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(resolved, dst)
                entries.append({"rel_path": rel_posix, "existed": True})
            else:
                entries.append({"rel_path": rel_posix, "existed": False})

        manifest = {
            "task_id": task_id,
            "project_root": str(root),
            "created_at": utc_now().isoformat(),
            "entries": entries,
        }
        (backup_dir / self.MANIFEST_FILENAME).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return backup_dir

    def generate_backup_diff(
        self,
        project_root: str | Path,
        backup_dir: str | Path,
    ) -> str:
        """基于 difflib 生成备份基线与当前工作区文件之间的行级 Diff。"""
        root = Path(project_root).resolve(strict=True)
        bdir = Path(backup_dir).resolve(strict=True)
        manifest_path = bdir / self.MANIFEST_FILENAME
        if not manifest_path.exists():
            raise FileNotFoundError(f"备份清单不存在: {manifest_path}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files_dir = bdir / "files"
        diffs: list[str] = []

        for entry in manifest.get("entries", []):
            rel_posix = str(entry["rel_path"])
            existed = bool(entry["existed"])
            current_path = ensure_within_root(root, rel_posix)
            backup_file = files_dir / rel_posix

            old_text = (
                backup_file.read_text(encoding="utf-8", errors="replace")
                if existed and backup_file.exists()
                else ""
            )
            new_text = (
                current_path.read_text(encoding="utf-8", errors="replace")
                if current_path.exists() and current_path.is_file()
                else ""
            )
            if old_text == new_text:
                continue

            from_label = f"a/{rel_posix}" if existed else "/dev/null"
            to_label = f"b/{rel_posix}" if current_path.exists() else "/dev/null"
            udiff = "".join(
                difflib.unified_diff(
                    old_text.splitlines(keepends=True),
                    new_text.splitlines(keepends=True),
                    fromfile=from_label,
                    tofile=to_label,
                )
            )
            if udiff:
                diffs.append(udiff.rstrip("\n"))

        return "\n".join(diffs) + ("\n" if diffs else "")

    def rollback(
        self,
        project_root: str | Path,
        backup_dir: str | Path,
    ) -> list[str]:
        """一键回滚：还原修改前的既有文件，并删除本次新建的文件。"""
        root = Path(project_root).resolve(strict=True)
        bdir = Path(backup_dir).resolve(strict=True)
        manifest_path = bdir / self.MANIFEST_FILENAME
        if not manifest_path.exists():
            raise FileNotFoundError(f"备份清单不存在: {manifest_path}")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        files_dir = bdir / "files"
        restored: list[str] = []

        for entry in manifest.get("entries", []):
            rel_posix = str(entry["rel_path"])
            existed = bool(entry["existed"])
            current_path = ensure_within_root(root, rel_posix)

            if existed:
                backup_file = files_dir / rel_posix
                if not backup_file.exists():
                    raise FileNotFoundError(f"缺失备份原文件: {backup_file}")
                current_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup_file, current_path)
                restored.append(rel_posix)
            else:
                if current_path.exists() and current_path.is_file():
                    current_path.unlink()
                    restored.append(rel_posix)
                    # 清理因新建文件产生的空父目录（不删项目根）
                    parent = current_path.parent
                    while parent != root and parent.exists():
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent

        return restored
