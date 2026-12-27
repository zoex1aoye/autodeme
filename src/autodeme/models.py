"""核心数据模型（Pydantic v2）：项目配置、自定义阶段、资产、Plan IR、冻结快照、回执与会话记录。"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field

from autodeme.db.spec import DbAccessMode, DbProfile
from autodeme.e2e.loopback import NetworkExposurePolicy
from autodeme.e2e.spec import AuthProfile, E2EPolicy, RuntimeTarget
from autodeme.semantic.spec import LspConfig


def utc_now() -> datetime:
    return datetime.now(UTC)


class AssetKind(StrEnum):
    RULE = "rule"
    SKILL = "skill"
    AGENT = "agent"
    TEMPLATE = "template"


class GitVerifyState(StrEnum):
    CLEAN = "clean"
    DIRTY = "dirty"
    COMMITTED_AHEAD = "committed_ahead"
    UNTRACKED = "untracked"
    BROKEN_LINK = "broken_link"
    OUT_OF_BOUNDS = "out_of_bounds"
    NOT_A_GIT_REPO = "not_a_git_repo"


class TaskStatus(StrEnum):
    QUEUED = "queued"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"
    FROZEN = "frozen"
    IMPLEMENTING = "implementing"
    VERIFYING = "verifying"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    DONE = "done"
    WAITING_INPUT = "waiting_input"
    BLOCKED = "blocked"
    FAILED = "failed"


class StageMode(StrEnum):
    """工作流阶段执行模式。"""

    INTERACTIVE_READONLY = "interactive_readonly"  # 对话对齐/只读
    AUTONOMOUS_WRITE = "autonomous_write"  # 冻结后自主实施/可写
    GATE_VERIFY = "gate_verify"  # 自动验收闸门/只读+跑验证
    GIT_ACTION = "git_action"  # 人工显式授权 Git 提交/合入


class LoadStrategy(StrEnum):
    """渐进式披露加载策略。"""

    AUTO = "auto"
    INLINE = "inline"
    INDEX_ONLY = "index_only"


class BranchStrategy(StrEnum):
    """Git 会话分支交付策略。"""

    NEW_BRANCH = "new_branch"  # 默认：按分支命名规则新建分支
    MERGE_INTO_EXISTING = (
        "merge_into_existing"  # 策略 A：临时 worktree 隔离开发，授权交付时合入目标既定分支
    )


class GitConventionConfig(BaseModel):
    """项目级 Git 分支命名与 Commit 规范配置。"""

    branch_template: str = "{type}/{month}/{slug}"
    commit_template: str = "{type}({scope}): {subject}"
    allowed_types: list[str] = Field(
        default_factory=lambda: ["feat", "fix", "refactor", "docs", "test", "chore"]
    )
    default_branch_strategy: BranchStrategy = BranchStrategy.NEW_BRANCH
    default_base_branch: str | None = None
    commit_language: str = "zh"


class AssetBinding(BaseModel):
    """阶段与资产（Rule / Skill）的显式绑定配置。"""

    asset_id: str
    load_strategy: LoadStrategy = LoadStrategy.AUTO


class StageDefinition(BaseModel):
    """可自定义工作流阶段定义。"""

    id: str
    name: str
    mode: StageMode
    agent_source: Literal["preset", "project"] = "preset"
    agent_id: str
    rule_bindings: list[AssetBinding] = Field(default_factory=list)
    skill_bindings: list[AssetBinding] = Field(default_factory=list)
    allow_skip: bool = False
    tools: list[str] = Field(default_factory=lambda: ["Read"])
    allowed_tools: list[str] = Field(default_factory=lambda: ["Read"])
    disallowed_tools: list[str] = Field(default_factory=list)
    permission_mode: str = "default"
    max_turns: int = 40
    model: str = "auto"
    enable_lsp: bool | None = None
    enable_db: bool | None = None
    enable_e2e: bool | None = None


class AssetLink(BaseModel):
    """以链接/相对路径定位的项目内资产配置项。"""

    id: str
    kind: AssetKind
    rel_path: str
    baseline_commit: str | None = None
    baseline_blob_hash: str | None = None


class AssetBaseline(BaseModel):
    """账本保存的本地基线快照（支持非 Git 项目的哈希比对与 difflib Diff）。"""

    project_id: str
    asset_id: str
    rel_path: str
    blob_hash: str
    content: str
    updated_at: datetime = Field(default_factory=utc_now)


class EndpointProfile(BaseModel):
    """全局 CodeBuddy SDK 端点配置（仅存元数据与 secret_ref，绝不存明文 API Key）。"""

    endpoint_id: str
    name: str
    internet_env: str = "default"  # default | cloudhosted | 自定义
    base_url: str | None = None
    default_model: str = "auto"
    secret_ref: str | None = None
    is_default: bool = False


class ReferenceRepo(BaseModel):
    """只读参考仓库声明（用于跨仓只读查询与对照重构，严禁写入）。"""

    id: str
    alias: str
    root_path: str
    purpose: str = ""
    enable_lsp: bool = False
    read_only: Literal[True] = True


class GlobalLspBudget(BaseModel):
    """全局 LSP 并发与内存预算配置。"""

    max_clients: int = 4
    total_memory_mb: int = 6144
    per_jdtls_mb: int = 2048
    per_vtsls_mb: int = 512
    idle_ttl_seconds: float = 600.0

    def effective_max_clients(self) -> int:
        if self.total_memory_mb <= 0:
            return max(1, self.max_clients)
        return max(1, min(self.max_clients, self.total_memory_mb // max(128, self.per_jdtls_mb)))


class ToolchainEntry(BaseModel):
    """全局多版本工具链条目（Git / Java / Node / Maven）。"""

    id: str
    kind: Literal["git", "java", "node", "maven"]
    name: str
    path: str
    version: str = ""
    source: Literal["auto", "manual"] = "auto"
    is_default: bool = False


class GlobalToolchains(BaseModel):
    """全局多版本工具链集合。"""

    entries: list[ToolchainEntry] = Field(default_factory=list)

    def default_for(self, kind: str) -> ToolchainEntry | None:
        for entry in self.entries:
            if entry.kind == kind and entry.is_default:
                return entry
        return None


class ProjectConfig(BaseModel):
    """多项目管理配置。"""

    project_id: str
    name: str
    root_path: str
    is_git_repo: bool = False
    asset_links: list[AssetLink] = Field(default_factory=list)
    stages: list[StageDefinition] = Field(default_factory=list)
    acceptance_commands: list[str] = Field(default_factory=list)
    git_conventions: GitConventionConfig = Field(default_factory=GitConventionConfig)
    lsp: LspConfig = Field(default_factory=LspConfig)
    reference_repos: list[ReferenceRepo] = Field(default_factory=list)
    db_profiles: list[DbProfile] = Field(default_factory=list)
    network_policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY
    runtime_targets: list[RuntimeTarget] = Field(default_factory=list)
    auth_profiles: list[AuthProfile] = Field(default_factory=list)
    e2e_policy: E2EPolicy = Field(default_factory=E2EPolicy)
    default_endpoint_id: str | None = None
    env_overrides: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class ParsedAsset(BaseModel):
    """解析并校验后的资产快照内容（兼容官方 .codebuddy Frontmatter 字段）。"""

    id: str
    kind: AssetKind
    rel_path: str
    resolved_path: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    always_apply: bool | None = None
    globs: list[str] = Field(default_factory=list)
    model: str | None = None
    tools: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)
    disallowed_tools: list[str] = Field(default_factory=list)
    permission_mode: str | None = None
    skills: list[str] = Field(default_factory=list)
    max_turns: int | None = None
    effort: str | None = None
    reference_files: list[str] = Field(default_factory=list)
    char_count: int = 0
    body: str
    blob_hash: str
    git_state: GitVerifyState
    frozen_path: str | None = None

    def model_post_init(self, __context: Any) -> None:
        if self.char_count == 0 and self.body:
            self.char_count = len(self.body)


class AssetGitReport(BaseModel):
    """面向配置面板与入队闸门的资产核验报告（兼容 Git 与非 Git 项目）。"""

    id: str
    kind: AssetKind
    rel_path: str
    resolved_path: str | None = None
    state: GitVerifyState
    current_blob_hash: str | None = None
    baseline_commit: str | None = None
    head_commit: str | None = None
    diff_preview: str = ""
    commits_ahead: list[str] = Field(default_factory=list)
    error: str | None = None


class PlanIR(BaseModel):
    """多轮对齐收敛产出的结构化方案中间表示。"""

    version: int = 1
    requirement: str = ""
    summary: str = ""
    reference_module: str | None = None
    focus_paths: list[str] = Field(default_factory=list)
    target_files: list[str] = Field(default_factory=list)
    forbidden_paths: list[str] = Field(default_factory=list)
    required_symbols: list[str] = Field(default_factory=list)
    business_params: dict[str, Any] = Field(default_factory=dict)
    acceptance_commands: list[str] = Field(default_factory=list)


class NodeSpec(BaseModel):
    """声明式工作流节点定义。"""

    id: str
    role: str
    agent_asset_id: str
    rule_asset_ids: list[str] = Field(default_factory=list)
    skill_asset_ids: list[str] = Field(default_factory=list)
    rule_bindings: list[AssetBinding] = Field(default_factory=list)
    skill_bindings: list[AssetBinding] = Field(default_factory=list)
    model: str = "auto"
    tools: list[str] = Field(default_factory=lambda: ["Read"])
    allowed_tools: list[str] = Field(default_factory=lambda: ["Read"])
    disallowed_tools: list[str] = Field(default_factory=list)
    permission_mode: str = "default"
    allowed_read_paths: list[str] = Field(default_factory=list)
    allowed_write_paths: list[str] = Field(default_factory=list)
    max_turns: int = 40
    enable_lsp: bool | None = None
    enable_db: bool | None = None
    enable_e2e: bool | None = None


class FrozenSnapshot(BaseModel):
    """入队或确认方案瞬间深拷贝冻结的不可变运行快照。"""

    schema_version: str = "2.0"
    revision: int = 1
    parent_revision: int | None = None
    reason: str = "initial"  # initial | rewind | patch
    frozen_at: datetime = Field(default_factory=utc_now)
    project_root: str
    execution_cwd: str | None = None
    snapshot_assets_dir: str | None = None
    temp_dir: str | None = None
    git_head: str | None = None
    plan: PlanIR
    acceptance_commands: list[str] = Field(default_factory=list)
    assets: dict[str, ParsedAsset] = Field(default_factory=dict)
    nodes: dict[str, NodeSpec] = Field(default_factory=dict)
    lsp_enabled: bool = False
    lsp_tools: list[str] = Field(default_factory=list)
    reference_repos: list[ReferenceRepo] = Field(default_factory=list)
    db_profile_id: str | None = None
    db_access_mode: DbAccessMode = DbAccessMode.NONE
    db_tools: list[str] = Field(default_factory=list)
    e2e_enabled: bool = False
    e2e_target_id: str | None = None
    e2e_auth_profile_id: str | None = None
    e2e_tools: list[str] = Field(default_factory=list)
    pre_context_digest: str = ""


class GateCheckResult(BaseModel):
    """单个确定性闸门（AST/Lint/单测）的检查结论。"""

    name: str
    passed: bool
    summary: str
    details_log_path: str | None = None


class Receipt(BaseModel):
    """回执小、日志大：每个节点或任务只保留结构化小回执与日志路径指针。"""

    node_id: str
    revision: int = 1
    kind: str = "stage"  # stage | patch | gate | pause | cancel | rewind | git
    status: str  # ok | blocked | failed
    summary: str
    session_id: str | None = None
    artifacts: list[str] = Field(default_factory=list)
    blocked_writes: list[str] = Field(default_factory=list)
    gate_results: list[GateCheckResult] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    log_path: str | None = None
    created_at: datetime = Field(default_factory=utc_now)


class ChatMessage(BaseModel):
    """对话对齐阶段的持久化消息（仅用于当前只读阶段回显，不回流后续写节点）。"""

    role: Literal["user", "assistant", "system"]
    stage_id: str
    content: str
    created_at: datetime = Field(default_factory=utc_now)


class StageArtifact(BaseModel):
    """每个阶段收敛产出的结构化产物，确认后冻结传递给下游阶段。"""

    stage_id: str
    revision: int = 1
    status: str = "draft"  # draft | frozen | stale | archived
    title: str = ""
    summary: str = ""
    content_md: str = ""
    plan_ir: PlanIR | None = None
    frozen: bool = False
    updated_at: datetime = Field(default_factory=utc_now)


class KnowledgeCard(BaseModel):
    """人工确认沉淀的 V1→V2 参考知识卡片（仅存账本数据目录，不污染目标仓库）。"""

    card_id: str
    project_id: str
    title: str
    globs: list[str] = Field(default_factory=list)
    source_task_id: str | None = None
    source_stage_id: str | None = None
    file_path: str = ""
    summary: str = ""
    created_at: datetime = Field(default_factory=utc_now)


class TaskRecord(BaseModel):
    """账本中的持久化任务/会话主记录。"""

    task_id: str
    project_id: str = ""
    project_root: str
    title: str
    status: TaskStatus = TaskStatus.QUEUED
    stages: list[StageDefinition] = Field(default_factory=list)
    current_stage_index: int = 0
    worktree_path: str | None = None
    branch_name: str | None = None
    branch_strategy: BranchStrategy = BranchStrategy.NEW_BRANCH
    base_branch: str | None = None
    target_branch: str | None = None
    commit_type: str = "feat"
    commit_scope: str = ""
    commit_subject: str = ""
    commit_ticket: str = ""
    commit_body: str = ""
    commit_draft: str = ""
    branch_locked: bool = False
    backup_dir: str | None = None
    temp_dir: str | None = None
    auto_titled: bool = False
    plan: PlanIR
    current_revision: int = 1
    messages: list[ChatMessage] = Field(default_factory=list)
    artifacts: dict[str, StageArtifact] = Field(default_factory=dict)
    artifact_history: list[StageArtifact] = Field(default_factory=list)
    snapshot: FrozenSnapshot | None = None
    snapshot_history: list[FrozenSnapshot] = Field(default_factory=list)
    receipts: list[Receipt] = Field(default_factory=list)
    patch_count: int = 0
    rebase_attempts: int = 0
    db_profile_id: str | None = None
    db_access_mode: DbAccessMode = DbAccessMode.NONE
    e2e_target_id: str | None = None
    e2e_auth_profile_id: str | None = None
    mounted_ref_repo_ids: list[str] = Field(default_factory=list)
    endpoint_id: str | None = None
    model_override: str | None = None
    error_message: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @property
    def current_stage(self) -> StageDefinition | None:
        if 0 <= self.current_stage_index < len(self.stages):
            return self.stages[self.current_stage_index]
        return None
