"""基于 aiosqlite 的持久化多项目任务账本（状态在账本，不在对话；回执小、日志大）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import aiosqlite

from autodeme.db.spec import DbAccessMode
from autodeme.models import (
    AssetBaseline,
    BranchStrategy,
    ChatMessage,
    EndpointProfile,
    FrozenSnapshot,
    GitConventionConfig,
    GlobalLspBudget,
    GlobalToolchains,
    KnowledgeCard,
    PlanIR,
    ProjectConfig,
    Receipt,
    StageArtifact,
    StageDefinition,
    TaskRecord,
    TaskStatus,
    utc_now,
)

_SENSITIVE_DEBUG_KEYS = (
    "api_key",
    "apikey",
    "auth_token",
    "token",
    "password",
    "secret",
    "authorization",
    "dsn",
    "cookie",
)


def _redact_debug_payload(value: Any) -> Any:
    """递归脱敏调试事件里的敏感字段，避免密钥/凭证落盘到 debug.jsonl。"""
    if isinstance(value, dict):
        return {
            str(k): (
                "[REDACTED]"
                if any(tok in str(k).lower() for tok in _SENSITIVE_DEBUG_KEYS)
                else _redact_debug_payload(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_debug_payload(item) for item in value]
    return value


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS projects (
    project_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    root_path TEXT NOT NULL UNIQUE,
    is_git_repo INTEGER NOT NULL DEFAULT 0,
    config_json TEXT NOT NULL,
    git_conventions_json TEXT,
    acceptance_commands_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asset_baselines (
    project_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    blob_hash TEXT NOT NULL,
    content TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (project_id, asset_id)
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL DEFAULT '',
    project_root TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    stages_json TEXT NOT NULL DEFAULT '[]',
    current_stage_index INTEGER NOT NULL DEFAULT 0,
    worktree_path TEXT,
    branch_name TEXT,
    branch_strategy TEXT NOT NULL DEFAULT 'new_branch',
    base_branch TEXT,
    target_branch TEXT,
    commit_type TEXT NOT NULL DEFAULT 'feat',
    commit_scope TEXT NOT NULL DEFAULT '',
    commit_subject TEXT NOT NULL DEFAULT '',
    commit_ticket TEXT NOT NULL DEFAULT '',
    commit_body TEXT NOT NULL DEFAULT '',
    commit_draft TEXT NOT NULL DEFAULT '',
    branch_locked INTEGER NOT NULL DEFAULT 0,
    backup_dir TEXT,
    temp_dir TEXT,
    auto_titled INTEGER NOT NULL DEFAULT 0,
    plan_json TEXT NOT NULL,
    current_revision INTEGER NOT NULL DEFAULT 1,
    snapshot_json TEXT,
    snapshot_history_json TEXT NOT NULL DEFAULT '[]',
    artifact_history_json TEXT NOT NULL DEFAULT '[]',
    patch_count INTEGER NOT NULL DEFAULT 0,
    rebase_attempts INTEGER NOT NULL DEFAULT 0,
    db_profile_id TEXT,
    db_access_mode TEXT NOT NULL DEFAULT 'none',
    e2e_target_id TEXT,
    e2e_auth_profile_id TEXT,
    mounted_ref_repo_ids_json TEXT NOT NULL DEFAULT '[]',
    endpoint_id TEXT,
    model_override TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_project_id ON tasks(project_id);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE INDEX IF NOT EXISTS idx_receipts_task_id ON receipts(task_id);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_task_id ON messages(task_id);

CREATE TABLE IF NOT EXISTS stage_artifacts (
    task_id TEXT NOT NULL,
    stage_id TEXT NOT NULL,
    artifact_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (task_id, stage_id),
    FOREIGN KEY (task_id) REFERENCES tasks(task_id)
);

CREATE TABLE IF NOT EXISTS endpoint_profiles (
    endpoint_id TEXT PRIMARY KEY,
    config_json TEXT NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_cards (
    card_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    meta_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_knowledge_cards_project_id ON knowledge_cards(project_id);
"""


class LedgerStore:
    """持久化多项目配置、非 Git 资产基线、会话、消息、产物、冻结快照与回执的异步账本。"""

    def __init__(
        self,
        db_path: str | Path,
        log_dir: str | Path | None = None,
        artifacts_dir: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.log_dir = Path(log_dir) if log_dir else self.db_path.parent / "logs"
        self.artifacts_dir = (
            Path(artifacts_dir) if artifacts_dir else self.db_path.parent / "artifacts"
        )
        self.knowledge_dir = self.db_path.parent / "knowledge"

    def get_task_artifacts_dir(self, task_id: str) -> Path:
        """返回会话持久产物目录（与账本同生命周期，关机重启不丢失）。"""
        cleaned = task_id.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(f"非法的 task_id（拒绝构造产物目录）: {task_id!r}")
        target = self.artifacts_dir / cleaned
        target.mkdir(parents=True, exist_ok=True)
        return target

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.executescript(_SCHEMA_SQL)
            # 兼容既有 SQLite 账本平滑迁移：缺列时安全补列
            async with db.execute("PRAGMA table_info(projects)") as cur:
                proj_cols = {row[1] for row in await cur.fetchall()}
            if "git_conventions_json" not in proj_cols:
                await db.execute("ALTER TABLE projects ADD COLUMN git_conventions_json TEXT")
            if "acceptance_commands_json" not in proj_cols:
                await db.execute("ALTER TABLE projects ADD COLUMN acceptance_commands_json TEXT")

            async with db.execute("PRAGMA table_info(tasks)") as cur:
                cols = {row[1] for row in await cur.fetchall()}
            if "temp_dir" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN temp_dir TEXT")
            if "auto_titled" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN auto_titled INTEGER NOT NULL DEFAULT 0"
                )
            if "branch_strategy" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN branch_strategy TEXT "
                    "NOT NULL DEFAULT 'new_branch'"
                )
            if "target_branch" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN target_branch TEXT")
            if "base_branch" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN base_branch TEXT")
            if "commit_type" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN commit_type TEXT NOT NULL DEFAULT 'feat'"
                )
            if "commit_scope" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN commit_scope TEXT NOT NULL DEFAULT ''"
                )
            if "commit_subject" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN commit_subject TEXT NOT NULL DEFAULT ''"
                )
            if "commit_ticket" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN commit_ticket TEXT NOT NULL DEFAULT ''"
                )
            if "commit_body" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN commit_body TEXT NOT NULL DEFAULT ''"
                )
            if "commit_draft" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN commit_draft TEXT NOT NULL DEFAULT ''"
                )
            if "branch_locked" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN branch_locked INTEGER NOT NULL DEFAULT 0"
                )
            if "current_revision" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN current_revision INTEGER NOT NULL DEFAULT 1"
                )
            if "snapshot_history_json" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN snapshot_history_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "artifact_history_json" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN artifact_history_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "patch_count" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN patch_count INTEGER NOT NULL DEFAULT 0"
                )
            if "rebase_attempts" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN rebase_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "db_profile_id" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN db_profile_id TEXT")
            if "db_access_mode" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN db_access_mode TEXT NOT NULL DEFAULT 'none'"
                )
            if "e2e_target_id" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN e2e_target_id TEXT")
            if "e2e_auth_profile_id" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN e2e_auth_profile_id TEXT")
            if "mounted_ref_repo_ids_json" not in cols:
                await db.execute(
                    "ALTER TABLE tasks ADD COLUMN mounted_ref_repo_ids_json "
                    "TEXT NOT NULL DEFAULT '[]'"
                )
            if "endpoint_id" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN endpoint_id TEXT")
            if "model_override" not in cols:
                await db.execute("ALTER TABLE tasks ADD COLUMN model_override TEXT")
            await db.commit()

    def write_node_log(self, task_id: str, node_id: str, content: str) -> str:
        """大日志/完整 Diff 落文件，不回流编排上下文。"""
        task_log_dir = self.log_dir / task_id
        task_log_dir.mkdir(parents=True, exist_ok=True)
        existing = sorted(task_log_dir.glob(f"{node_id}_*.log"))
        seq = len(existing) + 1
        log_file = task_log_dir / f"{node_id}_{seq:03d}.log"
        log_file.write_text(content, encoding="utf-8")
        return str(log_file)

    def append_debug_event(
        self,
        task_id: str,
        event_type: str,
        *,
        node_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        """向会话级 debug.jsonl 追加结构化闭环调试事件（敏感字段自动脱敏）。"""
        task_log_dir = self.log_dir / task_id
        task_log_dir.mkdir(parents=True, exist_ok=True)
        debug_file = task_log_dir / "debug.jsonl"
        safe_payload = _redact_debug_payload(payload or {})
        entry = {
            "ts": utc_now().isoformat(),
            "event": event_type,
            "node_id": node_id,
            "payload": safe_payload,
        }
        with debug_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return str(debug_file)

    def read_debug_events(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        """读取会话级 debug.jsonl 最近 N 条事件。"""
        debug_file = self.log_dir / task_id / "debug.jsonl"
        if not debug_file.exists():
            return []
        lines = debug_file.read_text(encoding="utf-8", errors="replace").splitlines()
        out: list[dict[str, Any]] = []
        for raw in lines[-max(1, limit) :]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    out.append(parsed)
            except json.JSONDecodeError:
                continue
        return out

    # ------------------------------------------------------------------
    # Projects CRUD
    # ------------------------------------------------------------------

    async def save_project(self, config: ProjectConfig) -> ProjectConfig:
        updated = config.model_copy(update={"updated_at": utc_now()})
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO projects (
                    project_id, name, root_path, is_git_repo, config_json,
                    git_conventions_json, acceptance_commands_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id) DO UPDATE SET
                    name = excluded.name,
                    root_path = excluded.root_path,
                    is_git_repo = excluded.is_git_repo,
                    config_json = excluded.config_json,
                    git_conventions_json = excluded.git_conventions_json,
                    acceptance_commands_json = excluded.acceptance_commands_json,
                    updated_at = excluded.updated_at
                """,
                (
                    updated.project_id,
                    updated.name,
                    updated.root_path,
                    1 if updated.is_git_repo else 0,
                    updated.model_dump_json(),
                    updated.git_conventions.model_dump_json(),
                    json.dumps(updated.acceptance_commands, ensure_ascii=False),
                    updated.created_at.isoformat(),
                    updated.updated_at.isoformat(),
                ),
            )
            await db.commit()
        return updated

    @staticmethod
    def _decode_project_row(row: aiosqlite.Row) -> ProjectConfig:
        proj = ProjectConfig.model_validate_json(row["config_json"])
        row_keys = row.keys()
        if "git_conventions_json" in row_keys and row["git_conventions_json"]:
            conv = GitConventionConfig.model_validate_json(row["git_conventions_json"])
            proj = proj.model_copy(update={"git_conventions": conv})
        if "acceptance_commands_json" in row_keys and row["acceptance_commands_json"]:
            cmds = [str(c) for c in json.loads(row["acceptance_commands_json"])]
            proj = proj.model_copy(update={"acceptance_commands": cmds})
        return proj

    async def get_project(self, project_id: str) -> ProjectConfig | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT config_json, git_conventions_json, acceptance_commands_json "
                "FROM projects WHERE project_id = ?",
                (project_id,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return None
        return self._decode_project_row(row)

    async def get_project_by_root(self, root_path: str | Path) -> ProjectConfig | None:
        resolved = str(Path(root_path).resolve())
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT config_json, git_conventions_json, acceptance_commands_json "
                "FROM projects WHERE root_path = ?",
                (resolved,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return None
        return self._decode_project_row(row)

    async def list_projects(self) -> list[ProjectConfig]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT config_json, git_conventions_json, acceptance_commands_json "
                "FROM projects ORDER BY updated_at DESC"
            ) as cur:
                rows = await cur.fetchall()
        return [self._decode_project_row(r) for r in rows]

    async def delete_project(self, project_id: str) -> None:
        """事务级删除项目配置、基线及该项目关联的全部会话、消息、产物与回执。"""
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "DELETE FROM messages WHERE task_id IN "
                "(SELECT task_id FROM tasks WHERE project_id = ?)",
                (project_id,),
            )
            await db.execute(
                "DELETE FROM stage_artifacts WHERE task_id IN "
                "(SELECT task_id FROM tasks WHERE project_id = ?)",
                (project_id,),
            )
            await db.execute(
                "DELETE FROM receipts WHERE task_id IN "
                "(SELECT task_id FROM tasks WHERE project_id = ?)",
                (project_id,),
            )
            await db.execute("DELETE FROM tasks WHERE project_id = ?", (project_id,))
            await db.execute("DELETE FROM asset_baselines WHERE project_id = ?", (project_id,))
            await db.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
            await db.commit()

    # ------------------------------------------------------------------
    # Asset Baselines（支持非 Git 本地哈希与原文 Diff）
    # ------------------------------------------------------------------

    async def upsert_asset_baseline(self, baseline: AssetBaseline) -> AssetBaseline:
        updated = baseline.model_copy(update={"updated_at": utc_now()})
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO asset_baselines (
                    project_id, asset_id, rel_path, blob_hash, content, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, asset_id) DO UPDATE SET
                    rel_path = excluded.rel_path,
                    blob_hash = excluded.blob_hash,
                    content = excluded.content,
                    updated_at = excluded.updated_at
                """,
                (
                    updated.project_id,
                    updated.asset_id,
                    updated.rel_path,
                    updated.blob_hash,
                    updated.content,
                    updated.updated_at.isoformat(),
                ),
            )
            await db.commit()
        return updated

    async def get_asset_baseline(self, project_id: str, asset_id: str) -> AssetBaseline | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM asset_baselines WHERE project_id = ? AND asset_id = ?",
                (project_id, asset_id),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return None
        return AssetBaseline(
            project_id=row["project_id"],
            asset_id=row["asset_id"],
            rel_path=row["rel_path"],
            blob_hash=row["blob_hash"],
            content=row["content"],
            updated_at=row["updated_at"],
        )

    async def list_asset_baselines(self, project_id: str) -> dict[str, AssetBaseline]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM asset_baselines WHERE project_id = ?",
                (project_id,),
            ) as cur:
                rows = await cur.fetchall()
        return {
            row["asset_id"]: AssetBaseline(
                project_id=row["project_id"],
                asset_id=row["asset_id"],
                rel_path=row["rel_path"],
                blob_hash=row["blob_hash"],
                content=row["content"],
                updated_at=row["updated_at"],
            )
            for row in rows
        }

    # ------------------------------------------------------------------
    # Tasks / Sessions
    # ------------------------------------------------------------------

    async def create_task(self, task: TaskRecord) -> TaskRecord:
        stages_json = json.dumps(
            [s.model_dump(mode="json") for s in task.stages], ensure_ascii=False
        )
        snapshot_history_json = json.dumps(
            [s.model_dump(mode="json") for s in task.snapshot_history], ensure_ascii=False
        )
        artifact_history_json = json.dumps(
            [a.model_dump(mode="json") for a in task.artifact_history], ensure_ascii=False
        )
        mounted_ref_repo_ids_json = json.dumps(task.mounted_ref_repo_ids, ensure_ascii=False)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO tasks (
                    task_id, project_id, project_root, title, status,
                    stages_json, current_stage_index, worktree_path, branch_name,
                    branch_strategy, base_branch, target_branch, commit_type, commit_scope,
                    commit_subject, commit_ticket, commit_body, commit_draft, branch_locked,
                    backup_dir, temp_dir, auto_titled,
                    plan_json, current_revision, snapshot_json,
                    snapshot_history_json, artifact_history_json,
                    patch_count, rebase_attempts,
                    db_profile_id, db_access_mode,
                    e2e_target_id, e2e_auth_profile_id, mounted_ref_repo_ids_json,
                    endpoint_id, model_override,
                    error_message, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    task.task_id,
                    task.project_id,
                    task.project_root,
                    task.title,
                    task.status.value,
                    stages_json,
                    task.current_stage_index,
                    task.worktree_path,
                    task.branch_name,
                    task.branch_strategy.value,
                    task.base_branch,
                    task.target_branch,
                    task.commit_type,
                    task.commit_scope,
                    task.commit_subject,
                    task.commit_ticket,
                    task.commit_body,
                    task.commit_draft,
                    1 if task.branch_locked else 0,
                    task.backup_dir,
                    task.temp_dir,
                    1 if task.auto_titled else 0,
                    task.plan.model_dump_json(),
                    task.current_revision,
                    task.snapshot.model_dump_json() if task.snapshot else None,
                    snapshot_history_json,
                    artifact_history_json,
                    task.patch_count,
                    task.rebase_attempts,
                    task.db_profile_id,
                    task.db_access_mode.value,
                    task.e2e_target_id,
                    task.e2e_auth_profile_id,
                    mounted_ref_repo_ids_json,
                    task.endpoint_id,
                    task.model_override,
                    task.error_message,
                    task.created_at.isoformat(),
                    task.updated_at.isoformat(),
                ),
            )
            await db.commit()
        return task

    async def update_task_title(
        self,
        task_id: str,
        title: str,
        *,
        auto_titled: bool = True,
    ) -> TaskRecord:
        """更新会话标题及 auto_titled 标记。"""
        current = await self.get_task(task_id)
        if current is None:
            raise KeyError(f"账本中不存在任务: {task_id}")
        now = utc_now()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE tasks
                SET title = ?, auto_titled = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (title, 1 if auto_titled else 0, now.isoformat(), task_id),
            )
            await db.commit()
        updated = await self.get_task(task_id)
        assert updated is not None
        return updated

    async def update_task(
        self,
        task_id: str,
        *,
        status: TaskStatus | None = None,
        plan: PlanIR | None = None,
        snapshot: FrozenSnapshot | None = None,
        allow_snapshot_replace: bool = False,
        current_revision: int | None = None,
        snapshot_history: list[FrozenSnapshot] | None = None,
        artifact_history: list[StageArtifact] | None = None,
        patch_count: int | None = None,
        rebase_attempts: int | None = None,
        error_message: str | None = None,
        clear_error: bool = False,
        current_stage_index: int | None = None,
        worktree_path: str | None = None,
        branch_name: str | None = None,
        branch_strategy: BranchStrategy | None = None,
        base_branch: str | None = None,
        target_branch: str | None = None,
        commit_type: str | None = None,
        commit_scope: str | None = None,
        commit_subject: str | None = None,
        commit_ticket: str | None = None,
        commit_body: str | None = None,
        commit_draft: str | None = None,
        branch_locked: bool | None = None,
        backup_dir: str | None = None,
        temp_dir: str | None = None,
        db_profile_id: str | None = None,
        clear_db_profile: bool = False,
        db_access_mode: DbAccessMode | None = None,
        e2e_target_id: str | None = None,
        clear_e2e_target: bool = False,
        e2e_auth_profile_id: str | None = None,
        clear_e2e_auth_profile: bool = False,
        mounted_ref_repo_ids: list[str] | None = None,
        endpoint_id: str | None = None,
        clear_endpoint: bool = False,
        model_override: str | None = None,
        clear_model_override: bool = False,
    ) -> TaskRecord:
        current = await self.get_task(task_id)
        if current is None:
            raise KeyError(f"账本中不存在任务: {task_id}")

        # 冻结快照一旦写入即不可变，仅显式 allow_snapshot_replace=True（回退新修订版）允许更新
        if current.snapshot is not None and snapshot is not None and not allow_snapshot_replace:
            raise RuntimeError(f"任务 {task_id} 的冻结快照已存在，禁止覆盖")

        new_status = status or current.status
        new_plan = plan or current.plan
        new_snapshot = snapshot if snapshot is not None else current.snapshot
        new_current_revision = (
            current_revision if current_revision is not None else current.current_revision
        )
        new_snapshot_history = (
            snapshot_history if snapshot_history is not None else current.snapshot_history
        )
        new_artifact_history = (
            artifact_history if artifact_history is not None else current.artifact_history
        )
        new_patch_count = patch_count if patch_count is not None else current.patch_count
        new_rebase_attempts = (
            rebase_attempts if rebase_attempts is not None else current.rebase_attempts
        )
        if clear_error:
            new_error = None
        elif error_message is not None:
            new_error = error_message
        else:
            new_error = current.error_message
        new_stage_idx = (
            current_stage_index if current_stage_index is not None else current.current_stage_index
        )
        new_wt = worktree_path if worktree_path is not None else current.worktree_path
        new_branch = branch_name if branch_name is not None else current.branch_name
        new_branch_strategy = (
            branch_strategy if branch_strategy is not None else current.branch_strategy
        )
        new_base_branch = base_branch if base_branch is not None else current.base_branch
        new_target_branch = target_branch if target_branch is not None else current.target_branch
        new_commit_type = commit_type if commit_type is not None else current.commit_type
        new_commit_scope = commit_scope if commit_scope is not None else current.commit_scope
        new_commit_subject = (
            commit_subject if commit_subject is not None else current.commit_subject
        )
        new_commit_ticket = commit_ticket if commit_ticket is not None else current.commit_ticket
        new_commit_body = commit_body if commit_body is not None else current.commit_body
        new_commit_draft = commit_draft if commit_draft is not None else current.commit_draft
        new_branch_locked = branch_locked if branch_locked is not None else current.branch_locked
        new_backup = backup_dir if backup_dir is not None else current.backup_dir
        new_temp_dir = temp_dir if temp_dir is not None else current.temp_dir
        if clear_db_profile:
            new_db_profile_id = None
        elif db_profile_id is not None:
            new_db_profile_id = db_profile_id
        else:
            new_db_profile_id = current.db_profile_id
        new_db_access_mode = (
            db_access_mode if db_access_mode is not None else current.db_access_mode
        )
        if clear_e2e_target:
            new_e2e_target_id = None
        elif e2e_target_id is not None:
            new_e2e_target_id = e2e_target_id
        else:
            new_e2e_target_id = current.e2e_target_id
        if clear_e2e_auth_profile:
            new_e2e_auth_profile_id = None
        elif e2e_auth_profile_id is not None:
            new_e2e_auth_profile_id = e2e_auth_profile_id
        else:
            new_e2e_auth_profile_id = current.e2e_auth_profile_id
        new_mounted_ref_repo_ids = (
            mounted_ref_repo_ids
            if mounted_ref_repo_ids is not None
            else current.mounted_ref_repo_ids
        )
        if clear_endpoint:
            new_endpoint_id = None
        elif endpoint_id is not None:
            new_endpoint_id = endpoint_id
        else:
            new_endpoint_id = current.endpoint_id
        if clear_model_override:
            new_model_override = None
        elif model_override is not None:
            new_model_override = model_override
        else:
            new_model_override = current.model_override
        now = utc_now()

        snapshot_history_json = json.dumps(
            [s.model_dump(mode="json") for s in new_snapshot_history], ensure_ascii=False
        )
        artifact_history_json = json.dumps(
            [a.model_dump(mode="json") for a in new_artifact_history], ensure_ascii=False
        )
        mounted_ref_repo_ids_json = json.dumps(new_mounted_ref_repo_ids, ensure_ascii=False)

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                UPDATE tasks
                SET status = ?, plan_json = ?, current_revision = ?, snapshot_json = ?,
                    snapshot_history_json = ?, artifact_history_json = ?,
                    patch_count = ?, rebase_attempts = ?,
                    db_profile_id = ?, db_access_mode = ?,
                    e2e_target_id = ?, e2e_auth_profile_id = ?,
                    mounted_ref_repo_ids_json = ?, endpoint_id = ?, model_override = ?,
                    error_message = ?, current_stage_index = ?,
                    worktree_path = ?, branch_name = ?,
                    branch_strategy = ?, base_branch = ?, target_branch = ?, commit_type = ?,
                    commit_scope = ?, commit_subject = ?, commit_ticket = ?, commit_body = ?,
                    commit_draft = ?, branch_locked = ?,
                    backup_dir = ?, temp_dir = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    new_status.value,
                    new_plan.model_dump_json(),
                    new_current_revision,
                    new_snapshot.model_dump_json() if new_snapshot else None,
                    snapshot_history_json,
                    artifact_history_json,
                    new_patch_count,
                    new_rebase_attempts,
                    new_db_profile_id,
                    new_db_access_mode.value,
                    new_e2e_target_id,
                    new_e2e_auth_profile_id,
                    mounted_ref_repo_ids_json,
                    new_endpoint_id,
                    new_model_override,
                    new_error,
                    new_stage_idx,
                    new_wt,
                    new_branch,
                    new_branch_strategy.value,
                    new_base_branch,
                    new_target_branch,
                    new_commit_type,
                    new_commit_scope,
                    new_commit_subject,
                    new_commit_ticket,
                    new_commit_body,
                    new_commit_draft,
                    1 if new_branch_locked else 0,
                    new_backup,
                    new_temp_dir,
                    now.isoformat(),
                    task_id,
                ),
            )
            await db.commit()

        updated = await self.get_task(task_id)
        assert updated is not None
        return updated

    async def append_receipt(self, task_id: str, receipt: Receipt) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO receipts (task_id, node_id, receipt_json, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    task_id,
                    receipt.node_id,
                    receipt.model_dump_json(),
                    receipt.created_at.isoformat(),
                ),
            )
            await db.commit()

    async def append_message(self, task_id: str, message: ChatMessage) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO messages (task_id, stage_id, role, content, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    message.stage_id,
                    message.role,
                    message.content,
                    message.created_at.isoformat(),
                ),
            )
            await db.commit()

    async def save_stage_artifact(self, task_id: str, artifact: StageArtifact) -> StageArtifact:
        updated = artifact.model_copy(update={"updated_at": utc_now()})
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO stage_artifacts (task_id, stage_id, artifact_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(task_id, stage_id) DO UPDATE SET
                    artifact_json = excluded.artifact_json,
                    updated_at = excluded.updated_at
                """,
                (
                    task_id,
                    updated.stage_id,
                    updated.model_dump_json(),
                    updated.updated_at.isoformat(),
                ),
            )
            await db.commit()
        return updated

    async def get_task(self, task_id: str) -> TaskRecord | None:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)) as cur:
                row = await cur.fetchone()
            if row is None:
                return None

            async with db.execute(
                "SELECT receipt_json FROM receipts WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ) as rcur:
                receipt_rows = await rcur.fetchall()

            async with db.execute(
                "SELECT stage_id, role, content, created_at FROM messages WHERE task_id = ? "
                "ORDER BY id ASC",
                (task_id,),
            ) as mcur:
                msg_rows = await mcur.fetchall()

            async with db.execute(
                "SELECT stage_id, artifact_json FROM stage_artifacts WHERE task_id = ?",
                (task_id,),
            ) as acur:
                art_rows = await acur.fetchall()

        receipts = [Receipt.model_validate_json(r["receipt_json"]) for r in receipt_rows]
        messages = [
            ChatMessage(
                stage_id=m["stage_id"],
                role=m["role"],
                content=m["content"],
                created_at=m["created_at"],
            )
            for m in msg_rows
        ]
        artifacts = {
            a["stage_id"]: StageArtifact.model_validate_json(a["artifact_json"]) for a in art_rows
        }
        stages = [StageDefinition.model_validate(item) for item in json.loads(row["stages_json"])]
        snapshot = (
            FrozenSnapshot.model_validate_json(row["snapshot_json"])
            if row["snapshot_json"]
            else None
        )
        row_keys = row.keys()
        snapshot_history_raw = (
            row["snapshot_history_json"]
            if "snapshot_history_json" in row_keys and row["snapshot_history_json"]
            else "[]"
        )
        artifact_history_raw = (
            row["artifact_history_json"]
            if "artifact_history_json" in row_keys and row["artifact_history_json"]
            else "[]"
        )
        snapshot_history = [
            FrozenSnapshot.model_validate(item) for item in json.loads(snapshot_history_raw)
        ]
        artifact_history = [
            StageArtifact.model_validate(item) for item in json.loads(artifact_history_raw)
        ]
        mounted_ref_raw = (
            row["mounted_ref_repo_ids_json"]
            if "mounted_ref_repo_ids_json" in row_keys and row["mounted_ref_repo_ids_json"]
            else "[]"
        )
        mounted_ref_repo_ids = [str(item) for item in json.loads(mounted_ref_raw)]
        return TaskRecord(
            task_id=row["task_id"],
            project_id=row["project_id"],
            project_root=row["project_root"],
            title=row["title"],
            status=TaskStatus(row["status"]),
            stages=stages,
            current_stage_index=row["current_stage_index"],
            worktree_path=row["worktree_path"],
            branch_name=row["branch_name"],
            branch_strategy=BranchStrategy(
                row["branch_strategy"] or BranchStrategy.NEW_BRANCH.value
            ),
            base_branch=row["base_branch"],
            target_branch=row["target_branch"],
            commit_type=row["commit_type"] or "feat",
            commit_scope=row["commit_scope"] or "",
            commit_subject=row["commit_subject"] or "",
            commit_ticket=row["commit_ticket"] or "",
            commit_body=row["commit_body"] or "",
            commit_draft=row["commit_draft"] or "",
            branch_locked=bool(row["branch_locked"]),
            backup_dir=row["backup_dir"],
            temp_dir=row["temp_dir"],
            auto_titled=bool(row["auto_titled"]),
            plan=PlanIR.model_validate(json.loads(row["plan_json"])),
            current_revision=int(row["current_revision"])
            if "current_revision" in row_keys and row["current_revision"] is not None
            else 1,
            messages=messages,
            artifacts=artifacts,
            artifact_history=artifact_history,
            snapshot=snapshot,
            snapshot_history=snapshot_history,
            receipts=receipts,
            patch_count=int(row["patch_count"])
            if "patch_count" in row_keys and row["patch_count"] is not None
            else 0,
            rebase_attempts=int(row["rebase_attempts"])
            if "rebase_attempts" in row_keys and row["rebase_attempts"] is not None
            else 0,
            db_profile_id=row["db_profile_id"] if "db_profile_id" in row_keys else None,
            db_access_mode=DbAccessMode(
                row["db_access_mode"]
                if "db_access_mode" in row_keys and row["db_access_mode"]
                else DbAccessMode.NONE.value
            ),
            e2e_target_id=row["e2e_target_id"] if "e2e_target_id" in row_keys else None,
            e2e_auth_profile_id=(
                row["e2e_auth_profile_id"] if "e2e_auth_profile_id" in row_keys else None
            ),
            mounted_ref_repo_ids=mounted_ref_repo_ids,
            endpoint_id=row["endpoint_id"] if "endpoint_id" in row_keys else None,
            model_override=row["model_override"] if "model_override" in row_keys else None,
            error_message=row["error_message"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    async def save_endpoint_profile(self, profile: EndpointProfile) -> EndpointProfile:
        """保存全局 SDK 端点元数据（is_default=True 时自动取消其他默认标记）。"""
        now = utc_now().isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            if profile.is_default:
                await db.execute("UPDATE endpoint_profiles SET is_default = 0")
                rows = await (
                    await db.execute("SELECT endpoint_id, config_json FROM endpoint_profiles")
                ).fetchall()
                for eid, cfg_json in rows:
                    if eid == profile.endpoint_id:
                        continue
                    old = EndpointProfile.model_validate_json(cfg_json)
                    if old.is_default:
                        await db.execute(
                            "UPDATE endpoint_profiles SET config_json = ?, is_default = 0 "
                            "WHERE endpoint_id = ?",
                            (old.model_copy(update={"is_default": False}).model_dump_json(), eid),
                        )
            await db.execute(
                """
                INSERT INTO endpoint_profiles (endpoint_id, config_json, is_default, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(endpoint_id) DO UPDATE SET
                    config_json = excluded.config_json,
                    is_default = excluded.is_default,
                    updated_at = excluded.updated_at
                """,
                (
                    profile.endpoint_id,
                    profile.model_dump_json(),
                    1 if profile.is_default else 0,
                    now,
                ),
            )
            await db.commit()
        return profile

    async def get_endpoint_profile(self, endpoint_id: str) -> EndpointProfile | None:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT config_json FROM endpoint_profiles WHERE endpoint_id = ?",
                (endpoint_id,),
            ) as cur:
                row = await cur.fetchone()
        if row is None:
            return None
        return EndpointProfile.model_validate_json(row[0])

    async def list_endpoint_profiles(self) -> list[EndpointProfile]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT config_json FROM endpoint_profiles "
                "ORDER BY is_default DESC, updated_at DESC"
            ) as cur:
                rows = await cur.fetchall()
        return [EndpointProfile.model_validate_json(r[0]) for r in rows]

    async def delete_endpoint_profile(self, endpoint_id: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("DELETE FROM endpoint_profiles WHERE endpoint_id = ?", (endpoint_id,))
            await db.commit()

    async def get_global_lsp_budget(self) -> GlobalLspBudget:
        """读取全局 LSP 并发与内存预算配置（未设置时返回默认值）。"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT value_json FROM app_settings WHERE key = ?",
                ("global_lsp_budget",),
            ) as cur:
                row = await cur.fetchone()
        if row is None or not row[0]:
            return GlobalLspBudget()
        return GlobalLspBudget.model_validate_json(row[0])

    async def save_global_lsp_budget(self, budget: GlobalLspBudget) -> GlobalLspBudget:
        """持久化全局 LSP 并发与内存预算配置。"""
        now = utc_now().isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                ("global_lsp_budget", budget.model_dump_json(), now),
            )
            await db.commit()
        return budget

    async def get_global_toolchains(self) -> GlobalToolchains:
        """读取全局多版本工具链配置（未设置时返回空集合）。"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT value_json FROM app_settings WHERE key = ?",
                ("global_toolchains",),
            ) as cur:
                row = await cur.fetchone()
        if row is None or not row[0]:
            return GlobalToolchains()
        return GlobalToolchains.model_validate_json(row[0])

    async def save_global_toolchains(self, toolchains: GlobalToolchains) -> GlobalToolchains:
        """持久化全局多版本工具链配置。"""
        now = utc_now().isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                ("global_toolchains", toolchains.model_dump_json(), now),
            )
            await db.commit()
        return toolchains

    async def get_diagnostics_debug(self) -> bool:
        """读取诊断 Debug 日志开关（默认关闭，使用 INFO 级别）。"""
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT value_json FROM app_settings WHERE key = ?",
                ("diagnostics_debug",),
            ) as cur:
                row = await cur.fetchone()
        if row is None or not row[0]:
            return False
        try:
            return bool(json.loads(row[0]).get("enabled", False))
        except Exception:
            return False

    async def set_diagnostics_debug(self, enabled: bool) -> bool:
        """持久化诊断 Debug 日志开关。"""
        now = utc_now().isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO app_settings (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                ("diagnostics_debug", json.dumps({"enabled": bool(enabled)}), now),
            )
            await db.commit()
        return bool(enabled)

    async def reconcile_interrupted_tasks(self) -> list[TaskRecord]:
        """启动对账：将服务重启遗留的运行中任务安全转为 PAUSED 并记录恢复提示回执。"""
        interrupted_statuses = (
            TaskStatus.PLANNING.value,
            TaskStatus.IMPLEMENTING.value,
            TaskStatus.VERIFYING.value,
        )
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT task_id FROM tasks WHERE status IN (?, ?, ?)",
                interrupted_statuses,
            ) as cur:
                rows = await cur.fetchall()

        reconciled: list[TaskRecord] = []
        summary = "服务重启中断，会话已安全暂停，可恢复或回退"
        for row in rows:
            tid = row["task_id"]
            task = await self.get_task(tid)
            if task is None:
                continue
            cur_stage_id = task.current_stage.id if task.current_stage else "system"
            await self.append_receipt(
                tid,
                Receipt(
                    node_id=cur_stage_id,
                    revision=task.current_revision,
                    kind="pause",
                    status="blocked",
                    summary=summary,
                ),
            )
            updated = await self.update_task(
                tid,
                status=TaskStatus.PAUSED,
                error_message=summary,
            )
            reconciled.append(updated)
        return reconciled

    async def list_tasks(
        self,
        *,
        project_id: str | None = None,
        limit: int = 50,
    ) -> list[TaskRecord]:
        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            if project_id is not None:
                query_sql = (
                    "SELECT task_id FROM tasks WHERE project_id = ? "
                    "ORDER BY updated_at DESC LIMIT ?"
                )
                params: tuple[object, ...] = (project_id, limit)
            else:
                query_sql = "SELECT task_id FROM tasks ORDER BY updated_at DESC LIMIT ?"
                params = (limit,)
            async with db.execute(query_sql, params) as cur:
                rows = await cur.fetchall()
        results: list[TaskRecord] = []
        for row in rows:
            task = await self.get_task(row["task_id"])
            if task is not None:
                results.append(task)
        return results

    # ------------------------------------------------------------------
    # Knowledge Cards（V1→V2 参考知识卡片，仅存账本数据目录）
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_safe_segment(value: str, field_name: str) -> str:
        cleaned = value.strip()
        if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
            raise ValueError(f"非法的 {field_name}（拒绝构造知识卡片路径）: {value!r}")
        return cleaned

    async def save_knowledge_card(
        self,
        card: KnowledgeCard,
        content_md: str,
    ) -> KnowledgeCard:
        """将知识卡片正文写入 <knowledge_dir>/<project_id>/<card_id>.md 并持久化元数据。"""
        safe_pid = self._validate_safe_segment(card.project_id, "project_id")
        safe_cid = self._validate_safe_segment(card.card_id, "card_id")
        proj_dir = self.knowledge_dir / safe_pid
        proj_dir.mkdir(parents=True, exist_ok=True)
        card_file = proj_dir / f"{safe_cid}.md"

        globs_yaml = json.dumps(card.globs, ensure_ascii=False)
        title_esc = json.dumps(card.title, ensure_ascii=False)
        header_lines = [
            "---",
            f"card_id: {safe_cid}",
            f"project_id: {safe_pid}",
            f"title: {title_esc}",
            f"globs: {globs_yaml}",
            "alwaysApply: false",
            f"source_task_id: {card.source_task_id or ''}",
            f"source_stage_id: {card.source_stage_id or ''}",
            f"created_at: {card.created_at.isoformat()}",
            "---",
            "",
        ]
        full_md = "\n".join(header_lines) + (content_md or "").lstrip("\n")
        card_file.write_text(full_md, encoding="utf-8")

        saved = card.model_copy(
            update={
                "card_id": safe_cid,
                "project_id": safe_pid,
                "file_path": str(card_file),
            }
        )
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO knowledge_cards (card_id, project_id, meta_json, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(card_id) DO UPDATE SET
                    project_id = excluded.project_id,
                    meta_json = excluded.meta_json
                """,
                (
                    saved.card_id,
                    saved.project_id,
                    saved.model_dump_json(),
                    saved.created_at.isoformat(),
                ),
            )
            await db.commit()
        return saved

    async def list_knowledge_cards(self, project_id: str) -> list[KnowledgeCard]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT meta_json FROM knowledge_cards WHERE project_id = ? "
                "ORDER BY created_at DESC",
                (project_id,),
            ) as cur:
                rows = await cur.fetchall()
        return [KnowledgeCard.model_validate_json(r[0]) for r in rows]

    def read_knowledge_card_content(self, card: KnowledgeCard) -> str:
        """读取知识卡片 Markdown 原文；缺失时返回空字符串。"""
        if not card.file_path:
            return ""
        path = Path(card.file_path)
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8")

    async def delete_knowledge_card(self, card_id: str) -> None:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT meta_json FROM knowledge_cards WHERE card_id = ?",
                (card_id,),
            ) as cur:
                row = await cur.fetchone()
            await db.execute("DELETE FROM knowledge_cards WHERE card_id = ?", (card_id,))
            await db.commit()
        if row is not None and row[0]:
            card = KnowledgeCard.model_validate_json(row[0])
            if card.file_path:
                card_path = Path(card.file_path)
                try:
                    card_path.resolve(strict=False).relative_to(
                        self.knowledge_dir.resolve(strict=False)
                    )
                except ValueError:
                    return
                if card_path.is_file():
                    card_path.unlink()
