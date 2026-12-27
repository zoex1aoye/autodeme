"""基于异步系统 git CLI（以及非 Git 项目本地哈希/difflib 降级）的链接资产核验器。"""

from __future__ import annotations

import asyncio
import difflib
from pathlib import Path

from autodeme.assets.resolver import (
    AssetResolutionError,
    PathBoundaryError,
    compute_git_blob_sha1,
    ensure_within_root,
)
from autodeme.models import AssetBaseline, AssetGitReport, AssetLink, GitVerifyState


def _build_unified_diff(old_text: str, new_text: str, rel_path: str) -> str:
    diff_lines = difflib.unified_diff(
        old_text.splitlines(keepends=True),
        new_text.splitlines(keepends=True),
        fromfile=f"a/{rel_path}",
        tofile=f"b/{rel_path}",
    )
    return "".join(diff_lines)[:4000]


class GitAssetVerifier:
    """精确核验链接资产的基线与变更状态：支持 Git 仓库与非 Git 项目双模核验。"""

    def __init__(self, project_root: str | Path) -> None:
        self.project_root = Path(project_root).resolve(strict=True)

    async def _run_git(self, *args: str) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(self.project_root),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )

    async def get_head_commit(self) -> str | None:
        rc, out, _ = await self._run_git("rev-parse", "--short", "HEAD")
        return out.strip() if rc == 0 and out.strip() else None

    async def is_git_repo(self) -> bool:
        rc, out, _ = await self._run_git("rev-parse", "--is-inside-work-tree")
        return rc == 0 and out.strip() == "true"

    async def verify_asset(
        self,
        link: AssetLink,
        *,
        baseline_hash: str | None = None,
        baseline_content: str | None = None,
    ) -> AssetGitReport:
        """核验单个链接资产：路径边界 -> 断链 -> Git 或非 Git 本地基线比对。"""
        try:
            resolved = ensure_within_root(self.project_root, link.rel_path)
        except PathBoundaryError as exc:
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                state=GitVerifyState.OUT_OF_BOUNDS,
                baseline_commit=link.baseline_commit,
                error=str(exc),
            )
        except AssetResolutionError as exc:
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                state=GitVerifyState.BROKEN_LINK,
                baseline_commit=link.baseline_commit,
                error=str(exc),
            )

        if not resolved.exists() or not resolved.is_file():
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                resolved_path=str(resolved),
                state=GitVerifyState.BROKEN_LINK,
                baseline_commit=link.baseline_commit,
                error=f"目标文件不存在: {link.rel_path}",
            )

        raw_bytes = resolved.read_bytes()
        current_blob = compute_git_blob_sha1(raw_bytes)
        rel_posix = resolved.relative_to(self.project_root).as_posix()

        # 非 Git 项目降级：基于账本基线哈希与 difflib 生成行级 Diff
        if not await self.is_git_repo():
            effective_baseline_hash = baseline_hash or link.baseline_blob_hash
            if effective_baseline_hash is None:
                return AssetGitReport(
                    id=link.id,
                    kind=link.kind,
                    rel_path=link.rel_path,
                    resolved_path=str(resolved),
                    state=GitVerifyState.NOT_A_GIT_REPO,
                    current_blob_hash=current_blob,
                    baseline_commit=link.baseline_commit,
                )
            if current_blob == effective_baseline_hash:
                return AssetGitReport(
                    id=link.id,
                    kind=link.kind,
                    rel_path=link.rel_path,
                    resolved_path=str(resolved),
                    state=GitVerifyState.CLEAN,
                    current_blob_hash=current_blob,
                    baseline_commit=link.baseline_commit,
                )
            current_text = raw_bytes.decode("utf-8", errors="replace")
            diff_preview = (
                _build_unified_diff(baseline_content, current_text, rel_posix)
                if baseline_content is not None
                else ""
            )
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                resolved_path=str(resolved),
                state=GitVerifyState.DIRTY,
                current_blob_hash=current_blob,
                baseline_commit=link.baseline_commit,
                diff_preview=diff_preview,
            )

        head_commit = await self.get_head_commit()

        # 1. 检查工作区追踪与未提交变更
        _, status_out, _ = await self._run_git("status", "--porcelain", "--", rel_posix)
        status_line = status_out.rstrip("\n")

        if status_line.startswith("??"):
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                resolved_path=str(resolved),
                state=GitVerifyState.UNTRACKED,
                current_blob_hash=current_blob,
                baseline_commit=link.baseline_commit,
                head_commit=head_commit,
            )

        if status_line:
            diff_ref = link.baseline_commit or "HEAD"
            _, diff_out, _ = await self._run_git("diff", diff_ref, "--", rel_posix)
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                resolved_path=str(resolved),
                state=GitVerifyState.DIRTY,
                current_blob_hash=current_blob,
                baseline_commit=link.baseline_commit,
                head_commit=head_commit,
                diff_preview=diff_out[:4000],
            )

        # 2. 若设置了基线 commit，检查基线之后是否有新提交改变了该文件
        if link.baseline_commit:
            rc_diff, _, _ = await self._run_git(
                "diff", "--quiet", link.baseline_commit, "HEAD", "--", rel_posix
            )
            if rc_diff == 1:
                _, log_out, _ = await self._run_git(
                    "log", f"{link.baseline_commit}..HEAD", "--oneline", "--", rel_posix
                )
                _, diff_out, _ = await self._run_git(
                    "diff", link.baseline_commit, "HEAD", "--", rel_posix
                )
                return AssetGitReport(
                    id=link.id,
                    kind=link.kind,
                    rel_path=link.rel_path,
                    resolved_path=str(resolved),
                    state=GitVerifyState.COMMITTED_AHEAD,
                    current_blob_hash=current_blob,
                    baseline_commit=link.baseline_commit,
                    head_commit=head_commit,
                    commits_ahead=[line for line in log_out.splitlines() if line.strip()],
                    diff_preview=diff_out[:4000],
                )

        # 3. 若设置了基线 blob hash 但无 baseline_commit，直接比对内容哈希
        effective_hash = baseline_hash or link.baseline_blob_hash
        if effective_hash and effective_hash != current_blob:
            diff_preview = ""
            if baseline_content is not None:
                diff_preview = _build_unified_diff(
                    baseline_content, raw_bytes.decode("utf-8", errors="replace"), rel_posix
                )
            return AssetGitReport(
                id=link.id,
                kind=link.kind,
                rel_path=link.rel_path,
                resolved_path=str(resolved),
                state=GitVerifyState.COMMITTED_AHEAD,
                current_blob_hash=current_blob,
                baseline_commit=link.baseline_commit,
                head_commit=head_commit,
                diff_preview=diff_preview,
            )

        return AssetGitReport(
            id=link.id,
            kind=link.kind,
            rel_path=link.rel_path,
            resolved_path=str(resolved),
            state=GitVerifyState.CLEAN,
            current_blob_hash=current_blob,
            baseline_commit=link.baseline_commit,
            head_commit=head_commit,
        )

    async def verify_all(
        self,
        links: list[AssetLink],
        *,
        baselines: dict[str, AssetBaseline] | None = None,
    ) -> list[AssetGitReport]:
        baseline_map = baselines or {}
        coros = []
        for link in links:
            bl = baseline_map.get(link.id)
            coros.append(
                self.verify_asset(
                    link,
                    baseline_hash=bl.blob_hash if bl else None,
                    baseline_content=bl.content if bl else None,
                )
            )
        return list(await asyncio.gather(*coros))
