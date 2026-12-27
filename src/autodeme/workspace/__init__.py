"""工作区隔离模块：Git Worktree 并行隔离与非 Git 路径分片锁/备份回滚。"""

from autodeme.workspace.isolation import (
    LocalBackupManager,
    PathOverlapLockManager,
    WorktreeInfo,
    WorktreeManager,
)

__all__ = [
    "LocalBackupManager",
    "PathOverlapLockManager",
    "WorktreeInfo",
    "WorktreeManager",
]
