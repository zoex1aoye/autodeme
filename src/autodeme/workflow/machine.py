"""基于 python-statemachine 的确定性工作流状态机与多项目/自定义阶段编排服务。"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from statemachine import State, StateMachine

from autodeme.assets.git_conventions import (
    parse_metadata_response,
    render_branch_name,
    render_commit_message,
)
from autodeme.assets.git_verify import GitAssetVerifier
from autodeme.assets.presets import get_preset_agent, get_stage_template
from autodeme.assets.resolver import (
    AssetResolver,
    compute_git_blob_sha1,
    ensure_within_root,
    freeze_assets_to_dir,
    scan_project_assets,
)
from autodeme.compiler.compiler import (
    CompiledNodeRequest,
    NodeCompiler,
    merge_acceptance_commands,
)
from autodeme.db.connector import ReadOnlyDbClient
from autodeme.db.spec import (
    DbAccessMode,
    DbEnvTier,
    DbHealthResult,
    DbProfile,
    db_mcp_tools_for_mode,
)
from autodeme.db.vault import SecretVault
from autodeme.e2e.runtime import RuntimeManager
from autodeme.e2e.spec import E2E_MCP_TOOLS, AuthProfile, RuntimeLease, RuntimeTarget
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    AssetBaseline,
    AssetGitReport,
    AssetLink,
    BranchStrategy,
    ChatMessage,
    EndpointProfile,
    FrozenSnapshot,
    GateCheckResult,
    GitConventionConfig,
    GitVerifyState,
    GlobalLspBudget,
    GlobalToolchains,
    KnowledgeCard,
    NodeSpec,
    ParsedAsset,
    PlanIR,
    ProjectConfig,
    Receipt,
    ReferenceRepo,
    StageArtifact,
    StageDefinition,
    StageMode,
    TaskRecord,
    TaskStatus,
    ToolchainEntry,
)
from autodeme.sdk_adapter.adapter import AgentRunner
from autodeme.sdk_adapter.model_catalog import ModelCatalogResult, ModelCatalogService
from autodeme.semantic.env_detect import discover_toolchains
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.spec import LSP_MCP_TOOL_NAMES, LspConfig
from autodeme.workspace.git_safety import (
    check_staged_commit_safety,
    run_command_in_process_group,
)
from autodeme.workspace.isolation import (
    LocalBackupManager,
    PathOverlapLockManager,
    SessionTempManager,
    WorktreeManager,
)
from autodeme.workspace.stage_templates import (
    format_template_prompt_hint,
    prepare_stage_templates,
    resolve_stage_artifact,
)

DEFAULT_SESSION_TITLES: frozenset[str] = frozenset({"", "新会话", "未命名", "未命名会话"})
_FALLBACK_INVALID_TITLES: frozenset[str] = frozenset({"节点执行完成", "新会话", "未命名"})
_PLAN_IR_BLOCK_RE = re.compile(r"```json:plan_ir\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```json\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)
_MODULE_MARKERS: tuple[str, ...] = ("pom.xml", "package.json", "pyproject.toml", "Cargo.toml")


def extract_plan_ir_block(markdown: str, base_plan: PlanIR) -> PlanIR | None:
    """从设计阶段 Markdown 回复中确定性提取 `json:plan_ir` 结构化范围块。

    仅覆盖 summary / target_files / forbidden_paths / acceptance_commands，
    保留既有 requirement 与 focus_paths；缺失或非法 JSON 时安全返回 None。
    """
    text = (markdown or "").strip()
    if not text:
        return None
    candidates = _PLAN_IR_BLOCK_RE.findall(text)
    if not candidates:
        candidates = _JSON_FENCE_RE.findall(text)[-1:]
    if not candidates:
        return None
    raw_json = candidates[-1].strip()
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    plan_keys = {"summary", "target_files", "forbidden_paths", "acceptance_commands"}
    if not any(k in data for k in plan_keys):
        return None

    def _clean_str_list(val: object) -> list[str]:
        if not isinstance(val, list):
            return []
        return list(dict.fromkeys(str(item).strip() for item in val if str(item).strip()))

    updates: dict[str, object] = {}
    if isinstance(data.get("summary"), str) and data["summary"].strip():
        updates["summary"] = data["summary"].strip()
    if "target_files" in data:
        updates["target_files"] = _clean_str_list(data["target_files"])
    if "forbidden_paths" in data:
        updates["forbidden_paths"] = _clean_str_list(data["forbidden_paths"])
    if "acceptance_commands" in data:
        updates["acceptance_commands"] = _clean_str_list(data["acceptance_commands"])
    if not updates:
        return None
    return base_plan.model_copy(update=updates)


async def resolve_changed_targets(
    exec_cwd: Path,
    *,
    maven_root_rel: str | None = None,
) -> tuple[list[str], list[str]]:
    """通过 git diff / ls-files 推导本次改动文件列表与受影响子模块列表。"""
    rc_d, out_d, _ = await run_command_in_process_group(
        ["git", "-C", str(exec_cwd), "diff", "--name-only"],
        cwd=exec_cwd,
        timeout_s=15.0,
    )
    rc_u, out_u, _ = await run_command_in_process_group(
        ["git", "-C", str(exec_cwd), "ls-files", "--others", "--exclude-standard"],
        cwd=exec_cwd,
        timeout_s=15.0,
    )
    raw_files: list[str] = []
    if rc_d == 0:
        raw_files.extend(ln.strip() for ln in out_d.splitlines() if ln.strip())
    if rc_u == 0:
        raw_files.extend(ln.strip() for ln in out_u.splitlines() if ln.strip())
    changed_files = list(dict.fromkeys(raw_files))

    root = exec_cwd.resolve(strict=False)
    maven_anchor = (root / maven_root_rel).resolve(strict=False) if maven_root_rel else root
    modules: list[str] = []
    for rel in changed_files:
        cur = (root / rel).resolve(strict=False).parent
        for parent in (cur, *cur.parents):
            if parent == maven_anchor or parent == root:
                break
            if any((parent / marker).is_file() for marker in _MODULE_MARKERS):
                try:
                    mod_rel = parent.relative_to(maven_anchor).as_posix()
                except ValueError:
                    mod_rel = parent.relative_to(root).as_posix()
                if mod_rel and mod_rel != "." and mod_rel not in modules:
                    modules.append(mod_rel)
                break
    return changed_files, modules


def _fallback_session_title(requirement: str) -> str:
    """将首条需求安全清洗并截取前 18 字作为降级会话标题。"""
    for raw_line in requirement.splitlines():
        cleaned = re.sub(r"^[#>*`\-\s]+", "", raw_line).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if cleaned:
            first_clause = re.split(r"[。！？!?；;]", cleaned, maxsplit=1)[0].strip() or cleaned
            return first_clause[:18]
    return "新会话"


def _sanitize_generated_title(raw: str) -> str:
    """清洗模型输出的短标题，去除常见前缀、引号与换行。"""
    for line in raw.splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        candidate = re.sub(r"^(?:标题|会话标题|短标题)[:：]\s*", "", candidate)
        candidate = candidate.strip(" \t\"'“”‘’《》【】[]「」`。.!！?？")
        candidate = re.sub(r"\s+", " ", candidate)
        if candidate:
            return candidate
    return ""


GateFn = Callable[[FrozenSnapshot], Awaitable[GateCheckResult] | GateCheckResult]
ScaffoldFn = Callable[[FrozenSnapshot], Awaitable[list[str]] | list[str]]


def _is_sensitive_diff_path(rel_path: str) -> bool:
    """判断路径是否属于敏感文件，防止 Diff 预览泄露凭证或状态文件。"""
    lower_name = Path(rel_path).name.lower()
    if lower_name == ".env" or lower_name.startswith(".env."):
        return True
    if lower_name.endswith((".key", ".pem")):
        return True
    if lower_name in {"vault.enc", "cookies.txt"}:
        return True
    return fnmatch.fnmatch(lower_name, "*storagestate*.json")


class StuckDetector:
    """轻量死循环/卡死检测护栏：连续同类错误、重复动作无进展或超重试上限立即停机。"""

    def __init__(
        self,
        *,
        max_same_error: int = 3,
        max_same_action: int = 4,
        max_retries: int = 3,
    ) -> None:
        self.max_same_error = max_same_error
        self.max_same_action = max_same_action
        self.max_retries = max_retries
        self._error_history: dict[tuple[str, str], list[str]] = {}
        self._action_history: dict[tuple[str, str], list[str]] = {}
        self._retry_counts: dict[tuple[str, str], int] = {}

    def record_error(self, task_id: str, stage_id: str, error_sig: str) -> str | None:
        key = (task_id, stage_id)
        norm = error_sig.strip()[:120]
        hist = self._error_history.setdefault(key, [])
        hist.append(norm)
        if len(hist) >= self.max_same_error and len(set(hist[-self.max_same_error :])) == 1:
            return f"阶段 {stage_id} 连续 {self.max_same_error} 次出现同类错误：{norm}"
        return None

    def record_action(self, task_id: str, stage_id: str, action_sig: str) -> str | None:
        key = (task_id, stage_id)
        norm = action_sig.strip()[:120]
        hist = self._action_history.setdefault(key, [])
        hist.append(norm)
        if len(hist) >= self.max_same_action and len(set(hist[-self.max_same_action :])) == 1:
            return f"阶段 {stage_id} 连续 {self.max_same_action} 次重复动作无进展：{norm}"
        return None

    def record_retry(self, task_id: str, stage_id: str) -> str | None:
        key = (task_id, stage_id)
        count = self._retry_counts.get(key, 0) + 1
        self._retry_counts[key] = count
        if count > self.max_retries:
            return f"阶段 {stage_id} 重试次数达到上限（{self.max_retries} 次）"
        return None

    def reset_stage(self, task_id: str, stage_id: str) -> None:
        key = (task_id, stage_id)
        self._error_history.pop(key, None)
        self._action_history.pop(key, None)
        self._retry_counts.pop(key, None)


class TaskStateMachine(StateMachine):
    """应用侧确定性状态机：模型不拥有调度权，状态流转严格受控。"""

    queued = State(value=TaskStatus.QUEUED.value, initial=True)
    planning = State(value=TaskStatus.PLANNING.value)
    awaiting_approval = State(value=TaskStatus.AWAITING_APPROVAL.value)
    frozen = State(value=TaskStatus.FROZEN.value)
    implementing = State(value=TaskStatus.IMPLEMENTING.value)
    verifying = State(value=TaskStatus.VERIFYING.value)
    paused = State(value=TaskStatus.PAUSED.value)
    cancelled = State(value=TaskStatus.CANCELLED.value, final=True)
    done = State(value=TaskStatus.DONE.value, final=True)
    waiting_input = State(value=TaskStatus.WAITING_INPUT.value)
    blocked = State(value=TaskStatus.BLOCKED.value)
    failed = State(value=TaskStatus.FAILED.value)

    start_planning = queued.to(planning) | awaiting_approval.to(planning)
    finish_planning = planning.to(awaiting_approval) | awaiting_approval.to(awaiting_approval)
    request_input = (
        planning.to(waiting_input)
        | awaiting_approval.to(waiting_input)
        | implementing.to(waiting_input)
    )
    resume_from_input = (
        waiting_input.to(planning)
        | waiting_input.to(awaiting_approval)
        | waiting_input.to(implementing)
    )
    pause = (
        queued.to(paused)
        | planning.to(paused)
        | awaiting_approval.to(paused)
        | frozen.to(paused)
        | implementing.to(paused)
        | verifying.to(paused)
        | waiting_input.to(paused)
        | blocked.to(paused)
    )
    resume_from_pause = paused.to(planning) | paused.to(awaiting_approval) | paused.to(queued)
    cancel = (
        queued.to(cancelled)
        | planning.to(cancelled)
        | awaiting_approval.to(cancelled)
        | frozen.to(cancelled)
        | implementing.to(cancelled)
        | verifying.to(cancelled)
        | paused.to(cancelled)
        | waiting_input.to(cancelled)
        | blocked.to(cancelled)
        | failed.to(cancelled)
    )
    approve_and_freeze = queued.to(frozen) | planning.to(frozen) | awaiting_approval.to(frozen)
    start_implement = frozen.to(implementing)
    start_verify = implementing.to(verifying) | frozen.to(verifying)
    await_git_approval = verifying.to(awaiting_approval)
    mark_done = verifying.to(done) | awaiting_approval.to(done) | implementing.to(done)
    mark_blocked = (
        queued.to(blocked)
        | planning.to(blocked)
        | awaiting_approval.to(blocked)
        | frozen.to(blocked)
        | implementing.to(blocked)
        | verifying.to(blocked)
    )
    mark_failed = (
        queued.to(failed)
        | planning.to(failed)
        | awaiting_approval.to(failed)
        | frozen.to(failed)
        | implementing.to(failed)
        | verifying.to(failed)
    )
    retry = blocked.to(queued) | failed.to(queued)


def _restore_machine(status: TaskStatus) -> TaskStateMachine:
    return TaskStateMachine(start_value=status.value)


def _current_status(sm: TaskStateMachine) -> TaskStatus:
    """使用 python-statemachine v3 的 configuration 属性读取当前状态值。"""
    state = next(iter(sm.configuration))
    return TaskStatus(state.value)


def _extract_failure_snippet(stdout: str, stderr: str, *, max_len: int = 180) -> str:
    """从命令输出提取最有诊断价值的失败行（优先 [ERROR]/FAILED，忽略 JDK WARNING 噪音）。"""
    all_lines = [ln.strip() for ln in (stdout + "\n" + stderr).splitlines() if ln.strip()]
    if not all_lines:
        return ""
    error_markers = ("[ERROR]", "ERROR:", "FAILED", "AssertionError", "Exception:")
    skip_substrings = (
        "-> [Help",
        "[ERROR] [Help",
        "Re-run Maven",
        "mvn <args>",
        "To see the full stack trace",
        "After correcting the problems",
    )
    for ln in reversed(all_lines):
        if (
            any(m in ln for m in error_markers)
            and not any(s in ln for s in skip_substrings)
            and not ln.startswith("[ERROR] ---")
        ):
            return ln[:max_len]
    non_warn = [ln for ln in all_lines if not ln.startswith(("WARNING:", "OpenJDK "))]
    if non_warn:
        return non_warn[-1][:max_len]
    return all_lines[-1][:max_len]


def _default_target_files_gate(snapshot: FrozenSnapshot) -> GateCheckResult:
    """当未提供自定义闸门时的默认确定性检查：目标文件存在且非空（目录前缀校验目录存在）。"""
    work_dir = Path(snapshot.execution_cwd or snapshot.project_root)
    missing: list[str] = []
    empty: list[str] = []
    for rel in snapshot.plan.target_files:
        p = ensure_within_root(work_dir, rel)
        is_dir_scope = rel.endswith("/") or (p.exists() and p.is_dir())
        if is_dir_scope:
            if not p.exists() or not p.is_dir():
                missing.append(rel)
            continue
        if not p.exists() or not p.is_file():
            missing.append(rel)
        elif p.stat().st_size == 0:
            empty.append(rel)
    if missing or empty:
        parts = []
        if missing:
            parts.append(f"缺失目标路径: {missing}")
        if empty:
            parts.append(f"空文件: {empty}")
        return GateCheckResult(
            name="target_files_non_empty",
            passed=False,
            summary="; ".join(parts),
        )
    return GateCheckResult(
        name="target_files_non_empty",
        passed=True,
        summary=f"目标路径校验通过（核验 {len(snapshot.plan.target_files)} 项）",
    )


class OrchestratorService:
    """核心编排服务：串联多项目管理、资产双模核验、工作区隔离、渐进式编译器、SDK 与硬闸门。"""

    def __init__(
        self,
        *,
        ledger: LedgerStore,
        compiler: NodeCompiler,
        runner: AgentRunner,
        worktree_manager: WorktreeManager | None = None,
        path_lock_manager: PathOverlapLockManager | None = None,
        backup_manager: LocalBackupManager | None = None,
        temp_manager: SessionTempManager | None = None,
        lsp_manager: LspClientManager | None = None,
        secret_vault: SecretVault | None = None,
        db_client: ReadOnlyDbClient | None = None,
        runtime_manager: RuntimeManager | None = None,
        model_catalog: ModelCatalogService | None = None,
    ) -> None:
        self.ledger = ledger
        self.compiler = compiler
        self.runner = runner
        self.worktree_manager = worktree_manager or WorktreeManager()
        self.path_lock_manager = path_lock_manager or PathOverlapLockManager()
        self.backup_manager = backup_manager or LocalBackupManager()
        self.temp_manager = temp_manager or SessionTempManager()
        self.lsp_manager = lsp_manager or LspClientManager()
        self.secret_vault = secret_vault or SecretVault()
        self.db_client = db_client or ReadOnlyDbClient(vault=self.secret_vault)
        self.runtime_manager = runtime_manager or RuntimeManager()
        self.model_catalog = model_catalog or ModelCatalogService()
        self._db_profile_cache: dict[str, DbProfile] = {}
        self._e2e_target_cache: dict[str, RuntimeTarget] = {}
        self._lsp_config_cache: dict[str, LspConfig] = {}
        self._project_id_cache: dict[str, str] = {}
        self._ref_repos_cache: dict[str, dict[str, tuple[str, LspConfig]]] = {}
        self._active_e2e_leases: dict[str, RuntimeLease] = {}
        self._active_e2e_leases_by_cwd: dict[str, RuntimeLease] = {}
        self._workspace_locks: dict[str, asyncio.Lock] = {}
        self._repo_merge_locks: dict[str, asyncio.Lock] = {}
        self._running_tasks: dict[str, asyncio.Task[object]] = {}
        self._progress_events: dict[str, list[dict[str, Any]]] = {}
        self._stuck_detector = StuckDetector()

    async def aclose(self) -> None:
        """关闭编排器持有的全部 LSP 子进程与活跃 E2E 运行时租约。"""
        await self.runtime_manager.release_all()
        self._active_e2e_leases.clear()
        self._active_e2e_leases_by_cwd.clear()
        await self.lsp_manager.aclose()

    def _cache_project_lsp_config(self, project: ProjectConfig) -> None:
        root_key = str(Path(project.root_path).resolve(strict=False))
        self._lsp_config_cache[root_key] = project.lsp.model_copy(deep=True)
        self._project_id_cache[root_key] = project.project_id

    def get_cached_project_id(self, cwd: str) -> str:
        key = str(Path(cwd).resolve(strict=False))
        return self._project_id_cache.get(key, cwd)

    def get_cached_lsp_config(self, cwd: str) -> LspConfig:
        key = str(Path(cwd).resolve(strict=False))
        cfg = self._lsp_config_cache.get(key)
        if cfg is not None:
            return cfg.model_copy(deep=True)
        return LspConfig(enabled=True)

    def _cache_reference_repos(
        self,
        cwd: str,
        project: ProjectConfig,
        mounted: list[ReferenceRepo],
    ) -> None:
        key = str(Path(cwd).resolve(strict=False))
        self._ref_repos_cache[key] = {
            r.alias: (r.root_path, project.lsp.model_copy(deep=True))
            for r in mounted
            if r.enable_lsp
        }

    def get_cached_reference_repos(self, cwd: str) -> dict[str, tuple[str, LspConfig]]:
        """返回指定工作目录下已挂载且启用 LSP 的只读参考仓库映射。"""
        key = str(Path(cwd).resolve(strict=False))
        cached = self._ref_repos_cache.get(key, {})
        return {alias: (root, cfg.model_copy(deep=True)) for alias, (root, cfg) in cached.items()}

    @staticmethod
    def _resolve_mounted_reference_repos(
        project: ProjectConfig,
        task: TaskRecord,
    ) -> list[ReferenceRepo]:
        mounted_ids = set(task.mounted_ref_repo_ids)
        return [r.model_copy(deep=True) for r in project.reference_repos if r.id in mounted_ids]

    async def save_reference_repo(self, project_id: str, repo: ReferenceRepo) -> ProjectConfig:
        """保存项目级只读参考仓库配置，校验 alias 唯一性、read_only 与规范化绝对路径。"""
        if repo.read_only is not True:
            raise ValueError("参考仓库必须严格只读（read_only 必须为 True）")
        alias = repo.alias.strip()
        if not alias:
            raise ValueError("参考仓库 alias 不能为空")
        norm_root = str(Path(repo.root_path).expanduser().resolve(strict=False))
        project = await self.get_project(project_id)
        for existing in project.reference_repos:
            if existing.id != repo.id and existing.alias == alias:
                raise ValueError(f"参考仓库 alias 已存在: {alias}")
        normalized = repo.model_copy(
            update={
                "alias": alias,
                "root_path": norm_root,
                "read_only": True,
            }
        )
        repos = [r for r in project.reference_repos if r.id != normalized.id]
        repos.append(normalized)
        updated = project.model_copy(update={"reference_repos": repos})
        return await self.ledger.save_project(updated)

    async def delete_reference_repo(self, project_id: str, repo_id: str) -> ProjectConfig:
        """删除项目级只读参考仓库配置。"""
        project = await self.get_project(project_id)
        repos = [r for r in project.reference_repos if r.id != repo_id]
        updated = project.model_copy(update={"reference_repos": repos})
        return await self.ledger.save_project(updated)

    async def update_session_reference_repos(
        self,
        task_id: str,
        repo_ids: list[str],
    ) -> TaskRecord:
        """更新当前会话挂载的只读参考仓库 ID 列表（不影响项目默认配置）。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        valid_ids = {r.id for r in project.reference_repos}
        deduped = list(dict.fromkeys(rid for rid in repo_ids if rid))
        unknown = [rid for rid in deduped if rid not in valid_ids]
        if unknown:
            raise ValueError(f"未知的参考仓库 ID: {', '.join(unknown)}")
        return await self.ledger.update_task(task_id, mounted_ref_repo_ids=deduped)

    async def get_global_lsp_budget(self) -> GlobalLspBudget:
        """读取全局 LSP 并发与内存预算配置。"""
        return await self.ledger.get_global_lsp_budget()

    async def save_global_lsp_budget(self, budget: GlobalLspBudget) -> GlobalLspBudget:
        """保存全局 LSP 预算配置并立即应用至内存中的 LspClientManager。"""
        saved = await self.ledger.save_global_lsp_budget(budget)
        self.lsp_manager.apply_budget(
            max_clients=saved.effective_max_clients(),
            idle_ttl_seconds=saved.idle_ttl_seconds,
        )
        return saved

    async def get_global_toolchains(self) -> GlobalToolchains:
        """读取全局多版本工具链配置。"""
        return await self.ledger.get_global_toolchains()

    async def save_global_toolchains(self, toolchains: GlobalToolchains) -> GlobalToolchains:
        """保存全局多版本工具链配置。"""
        return await self.ledger.save_global_toolchains(toolchains)

    async def get_diagnostics_debug(self) -> bool:
        """读取诊断 Debug 日志开关状态。"""
        return await self.ledger.get_diagnostics_debug()

    async def set_diagnostics_debug(self, enabled: bool) -> bool:
        """保存并热切换诊断 Debug 日志级别（保留最近 7 天，无需重启）。"""
        from autodeme.diagnostics import set_runtime_log_level

        saved = await self.ledger.set_diagnostics_debug(enabled)
        set_runtime_log_level(debug=saved)
        return saved

    async def export_diagnostics_package(self) -> Path:
        """打包最近 7 天的应用日志、崩溃日志、脱敏 debug.jsonl 与系统摘要。"""
        from autodeme.diagnostics import export_diagnostics_zip

        toolchains = await self.ledger.get_global_toolchains()
        budget = await self.ledger.get_global_lsp_budget()
        extra = {
            "toolchains_count": len(toolchains.entries),
            "lsp_budget_max_clients": budget.effective_max_clients(),
        }
        return export_diagnostics_zip(logs_dir=self.ledger.log_dir, extra_info=extra)

    async def scan_and_merge_toolchains(self, *, run_version: bool = True) -> GlobalToolchains:
        """自动扫描本机工具链并安全合并（保留用户手动条目与既有默认选择）。"""
        discovered = discover_toolchains(run_version=run_version)
        current = await self.ledger.get_global_toolchains()
        merged = list(current.entries)
        existing_paths: set[tuple[str, str]] = {
            (e.kind, str(Path(e.path).resolve(strict=False))) for e in merged
        }
        has_default: set[str] = {e.kind for e in merged if e.is_default}

        for entry in discovered:
            resolved = str(Path(entry.path).resolve(strict=False))
            key = (entry.kind, resolved)
            if key in existing_paths:
                continue
            existing_paths.add(key)
            is_default = entry.kind not in has_default
            if is_default:
                has_default.add(entry.kind)
            merged.append(entry.model_copy(update={"path": resolved, "is_default": is_default}))

        return await self.ledger.save_global_toolchains(GlobalToolchains(entries=merged))

    async def upsert_toolchain_entry(self, entry: ToolchainEntry) -> GlobalToolchains:
        """新增或更新工具链条目；当 ``is_default=True`` 时清除同 kind 其他默认标记。"""
        current = await self.ledger.get_global_toolchains()
        updated: list[ToolchainEntry] = []
        replaced = False
        for existing in current.entries:
            if existing.id == entry.id:
                updated.append(entry.model_copy(deep=True))
                replaced = True
            elif entry.is_default and existing.kind == entry.kind and existing.is_default:
                updated.append(existing.model_copy(update={"is_default": False}))
            else:
                updated.append(existing)
        if not replaced:
            updated.append(entry.model_copy(deep=True))
        return await self.ledger.save_global_toolchains(GlobalToolchains(entries=updated))

    async def delete_toolchain_entry(self, entry_id: str) -> GlobalToolchains:
        """按 id 删除指定工具链条目。"""
        current = await self.ledger.get_global_toolchains()
        remaining = [e for e in current.entries if e.id != entry_id]
        return await self.ledger.save_global_toolchains(GlobalToolchains(entries=remaining))

    def get_lsp_status_snapshot(self) -> dict[str, object]:
        """返回当前 LSP 客户端池状态摘要。"""
        return self.lsp_manager.status_snapshot()

    def _resolve_stage_lsp_enabled(
        self, project: ProjectConfig, stage: StageDefinition | None = None
    ) -> bool:
        if stage is not None and stage.enable_lsp is not None:
            return stage.enable_lsp
        return project.lsp.enabled

    @staticmethod
    def _db_mode_rank(mode: DbAccessMode) -> int:
        if mode == DbAccessMode.READONLY_ROWS:
            return 2
        if mode == DbAccessMode.SCHEMA_ONLY:
            return 1
        return 0

    def _cache_project_db_profiles(self, project: ProjectConfig) -> None:
        for profile in project.db_profiles:
            self._db_profile_cache[profile.profile_id] = profile.model_copy(deep=True)

    def get_cached_db_profile(self, profile_id: str | None) -> DbProfile | None:
        if not profile_id:
            return None
        return self._db_profile_cache.get(profile_id)

    def _resolve_stage_db_binding(
        self,
        project: ProjectConfig,
        task: TaskRecord,
        stage: StageDefinition | None = None,
    ) -> tuple[str | None, DbAccessMode, list[str]]:
        self._cache_project_db_profiles(project)
        if stage is not None and stage.enable_db is False:
            return None, DbAccessMode.NONE, []
        if not task.db_profile_id or task.db_access_mode == DbAccessMode.NONE:
            return None, DbAccessMode.NONE, []
        profile = next(
            (p for p in project.db_profiles if p.profile_id == task.db_profile_id),
            None,
        )
        if profile is None or profile.env_tier == DbEnvTier.PROD_BLOCKED:
            return None, DbAccessMode.NONE, []
        effective_mode = task.db_access_mode
        if self._db_mode_rank(effective_mode) > self._db_mode_rank(profile.max_mode):
            effective_mode = profile.max_mode
        if effective_mode == DbAccessMode.NONE:
            return None, DbAccessMode.NONE, []
        return profile.profile_id, effective_mode, db_mcp_tools_for_mode(effective_mode)

    async def save_db_profile(
        self,
        project_id: str,
        profile: DbProfile,
        *,
        secret_payload: str | None = None,
    ) -> ProjectConfig:
        """保存项目级非敏感 DB 配置元数据；若提供 secret_payload 则仅写入本地凭证库。"""
        project = await self.get_project(project_id)
        if secret_payload is not None and secret_payload.strip():
            if not profile.secret_ref.startswith("env:"):
                self.secret_vault.store_secret(profile.secret_ref, secret_payload.strip())
        profiles = [p for p in project.db_profiles if p.profile_id != profile.profile_id]
        profiles.append(profile.model_copy(deep=True))
        updated = project.model_copy(update={"db_profiles": profiles})
        saved = await self.ledger.save_project(updated)
        self._cache_project_db_profiles(saved)
        return saved

    async def delete_db_profile(self, project_id: str, profile_id: str) -> ProjectConfig:
        """删除项目级 DB 配置元数据并清理对应本地 vault 凭证（不影响 env: 变量）。"""
        project = await self.get_project(project_id)
        target = next((p for p in project.db_profiles if p.profile_id == profile_id), None)
        if target is not None and not target.secret_ref.startswith("env:"):
            self.secret_vault.delete_secret(target.secret_ref)
        profiles = [p for p in project.db_profiles if p.profile_id != profile_id]
        updated = project.model_copy(update={"db_profiles": profiles})
        saved = await self.ledger.save_project(updated)
        self._db_profile_cache.pop(profile_id, None)
        return saved

    async def test_db_profile(self, project_id: str, profile_id: str) -> DbHealthResult:
        """宿主机侧无泄露连通性探测：仅返回安全枚举、可见表数量与耗时。"""
        project = await self.get_project(project_id)
        profile = next((p for p in project.db_profiles if p.profile_id == profile_id), None)
        if profile is None:
            raise KeyError(f"项目 {project_id} 中未找到数据库环境: {profile_id}")
        return self.db_client.health_check(profile)

    async def update_session_db_binding(
        self,
        task_id: str,
        *,
        profile_id: str | None,
        access_mode: DbAccessMode,
    ) -> TaskRecord:
        """仅更新当前会话的数据库环境与访问粒度，绝不反向修改项目默认 db_profiles。"""
        task = await self.get_session(task_id)
        if not profile_id or access_mode == DbAccessMode.NONE:
            return await self.ledger.update_task(
                task_id,
                clear_db_profile=True,
                db_access_mode=DbAccessMode.NONE,
            )
        project = await self.get_project(task.project_id)
        profile = next((p for p in project.db_profiles if p.profile_id == profile_id), None)
        if profile is None:
            raise KeyError(f"项目 {task.project_id} 中未找到数据库环境: {profile_id}")
        if profile.env_tier == DbEnvTier.PROD_BLOCKED:
            raise ValueError("生产环境已硬性禁止在会话中绑定")
        if self._db_mode_rank(access_mode) > self._db_mode_rank(profile.max_mode):
            raise ValueError(
                f"当前环境 {profile.label} 最高只允许 {profile.max_mode.value} 模式，"
                f"拒绝提升至 {access_mode.value}"
            )
        self._cache_project_db_profiles(project)
        return await self.ledger.update_task(
            task_id,
            db_profile_id=profile.profile_id,
            db_access_mode=access_mode,
        )

    # ------------------------------------------------------------------
    # 全局多企业 SDK 端点配置（全局默认 -> 项目默认 -> 会话覆盖）
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_endpoint_base_url(raw_url: str | None) -> str | None:
        cleaned = (raw_url or "").strip().rstrip("/")
        if not cleaned:
            return None
        if not cleaned.endswith("/v2"):
            cleaned = f"{cleaned}/v2"
        return cleaned

    async def save_endpoint_profile(
        self,
        profile: EndpointProfile,
        *,
        api_key: str | None = None,
    ) -> EndpointProfile:
        """保存全局 SDK 端点元数据；若提供 api_key 则仅写入本地 SecretVault。"""
        norm_url = self._normalize_endpoint_base_url(profile.base_url)
        secret_ref = profile.secret_ref
        if api_key is not None and api_key.strip():
            secret_ref = secret_ref or f"vault:endpoint:{profile.endpoint_id}"
            if not secret_ref.startswith("env:"):
                self.secret_vault.store_secret(secret_ref, api_key.strip())
        saved_prof = profile.model_copy(update={"base_url": norm_url, "secret_ref": secret_ref})
        return await self.ledger.save_endpoint_profile(saved_prof)

    async def list_endpoint_profiles(self) -> list[EndpointProfile]:
        return await self.ledger.list_endpoint_profiles()

    async def delete_endpoint_profile(self, endpoint_id: str) -> None:
        existing = await self.ledger.get_endpoint_profile(endpoint_id)
        if existing and existing.secret_ref and not existing.secret_ref.startswith("env:"):
            self.secret_vault.delete_secret(existing.secret_ref)
        await self.ledger.delete_endpoint_profile(endpoint_id)

    async def update_session_endpoint(
        self,
        task_id: str,
        endpoint_id: str | None,
    ) -> TaskRecord:
        """仅更新当前会话的 SDK 端点覆盖（None 表示恢复继承项目/全局默认）。"""
        await self.get_session(task_id)
        if not endpoint_id:
            return await self.ledger.update_task(task_id, clear_endpoint=True)
        prof = await self.ledger.get_endpoint_profile(endpoint_id)
        if prof is None:
            raise KeyError(f"全局端点配置中未找到端点: {endpoint_id}")
        return await self.ledger.update_task(task_id, endpoint_id=prof.endpoint_id)

    async def update_session_model(
        self,
        task_id: str,
        model_override: str | None,
    ) -> TaskRecord:
        """仅更新当前会话的模型覆盖（None 或空串表示恢复按阶段/端点/预设默认解析）。"""
        await self.get_session(task_id)
        cleaned = (model_override or "").strip()
        if not cleaned:
            return await self.ledger.update_task(task_id, clear_model_override=True)
        return await self.ledger.update_task(task_id, model_override=cleaned)

    async def list_available_models(
        self,
        *,
        task_id: str | None = None,
        project_id: str | None = None,
        endpoint_id: str | None = None,
        force_refresh: bool = False,
    ) -> ModelCatalogResult:
        """列出当前端点/账号可用的模型（按 endpoint_id 缓存 10 分钟，支持手动刷新）。"""
        task = await self.get_session(task_id) if task_id else None
        effective_project_id = project_id or (task.project_id if task else None)
        project = (
            await self.ledger.get_project(effective_project_id) if effective_project_id else None
        )
        if endpoint_id:
            prof = await self.ledger.get_endpoint_profile(endpoint_id)
            ep_env = dict(project.env_overrides) if project else {}
            if prof is not None:
                if prof.internet_env and prof.internet_env != "default":
                    ep_env["CODEBUDDY_INTERNET_ENVIRONMENT"] = prof.internet_env
                if prof.base_url:
                    ep_env["CODEBUDDY_BASE_URL"] = prof.base_url
                if prof.secret_ref:
                    secret = self.secret_vault.get_secret(prof.secret_ref)
                    if secret:
                        ep_env["CODEBUDDY_API_KEY"] = secret
            ep_obj = prof
        else:
            ep_env, ep_obj = await self.resolve_effective_endpoint_env(project, task)
        cache_key = ep_obj.endpoint_id if ep_obj else "__default__"
        fallback_model = ep_obj.default_model if ep_obj else "auto"
        return await self.model_catalog.list_models(
            cache_key,
            env_overrides=ep_env or None,
            fallback_model=fallback_model,
            force_refresh=force_refresh,
        )

    def get_debug_events(self, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        """读取会话级 debug.jsonl 事件流（只读，已脱敏）。"""
        return self.ledger.read_debug_events(task_id, limit=limit)

    def record_progress(
        self,
        task_id: str,
        *,
        node_id: str,
        kind: str,
        message: str,
        turn: int = 0,
        detail: str = "",
    ) -> None:
        """记录会话级轻量运行进度事件（内存保留最近 100 条）。"""
        events = self._progress_events.setdefault(task_id, [])
        events.append(
            {
                "ts": datetime.now(UTC).isoformat(),
                "node_id": node_id,
                "kind": kind,
                "message": message,
                "turn": turn,
                "detail": detail,
            }
        )
        if len(events) > 100:
            del events[:-100]

    def get_recent_progress(self, task_id: str, *, limit: int = 30) -> list[dict[str, Any]]:
        """获取指定会话最近的轻量运行进度事件。"""
        events = self._progress_events.get(task_id, [])
        if limit <= 0:
            return []
        return list(events[-limit:])

    async def resolve_effective_endpoint_env(
        self,
        project: ProjectConfig | None,
        task: TaskRecord | None,
    ) -> tuple[dict[str, str], EndpointProfile | None]:
        """按「会话覆盖 -> 项目默认 -> 全局默认」解析最终端点环境变量（密钥仅内存注入）。"""
        chosen: EndpointProfile | None = None
        if task is not None and task.endpoint_id:
            chosen = await self.ledger.get_endpoint_profile(task.endpoint_id)
        if chosen is None and project is not None and project.default_endpoint_id:
            chosen = await self.ledger.get_endpoint_profile(project.default_endpoint_id)
        if chosen is None:
            profiles = await self.ledger.list_endpoint_profiles()
            chosen = next((p for p in profiles if p.is_default), None)

        merged_env = dict(project.env_overrides) if project is not None else {}
        if chosen is None:
            return merged_env, None

        if chosen.internet_env and chosen.internet_env != "default":
            merged_env["CODEBUDDY_INTERNET_ENVIRONMENT"] = chosen.internet_env
        if chosen.base_url:
            merged_env["CODEBUDDY_BASE_URL"] = chosen.base_url
        if chosen.secret_ref:
            api_key = self.secret_vault.resolve_secret(chosen.secret_ref)
            if api_key:
                merged_env["CODEBUDDY_API_KEY"] = api_key
        return merged_env, chosen

    # ------------------------------------------------------------------
    # E2E 运行目标与 AuthProfile（仅本会话生效，凭证严禁落账本）
    # ------------------------------------------------------------------

    def _cache_project_e2e_targets(self, project: ProjectConfig) -> None:
        for target in project.runtime_targets:
            self._e2e_target_cache[target.id] = target.model_copy(deep=True)

    def get_cached_e2e_target(self, target_id: str | None) -> RuntimeTarget | None:
        if not target_id:
            return None
        return self._e2e_target_cache.get(target_id)

    def register_active_e2e_lease(self, task_id: str, cwd: str | Path, lease: RuntimeLease) -> None:
        """同时按 task_id 与规范化 cwd 登记活跃 E2E 租约，供 _mcp_factory 精准查询。"""
        self._active_e2e_leases[task_id] = lease
        cwd_key = str(Path(cwd).resolve(strict=False))
        self._active_e2e_leases_by_cwd[cwd_key] = lease

    def unregister_active_e2e_lease(self, task_id: str, cwd: str | Path | None = None) -> None:
        self._active_e2e_leases.pop(task_id, None)
        if cwd is not None:
            cwd_key = str(Path(cwd).resolve(strict=False))
            self._active_e2e_leases_by_cwd.pop(cwd_key, None)

    def get_active_e2e_lease(self, key: str) -> RuntimeLease | None:
        lease = self._active_e2e_leases.get(key)
        if lease is not None:
            return lease
        cwd_key = str(Path(key).resolve(strict=False))
        return self._active_e2e_leases_by_cwd.get(cwd_key)

    @staticmethod
    def _format_upstream_frozen_artifacts(
        task: TaskRecord,
        *,
        max_total_chars: int = 12000,
    ) -> str:
        """收集当前阶段之前全部已冻结且非 stale 的阶段产物正文，防止跨阶段只剩 300 字摘要。"""
        chunks: list[str] = []
        used = 0
        for st in task.stages[: task.current_stage_index]:
            art = task.artifacts.get(st.id)
            if art is None or not art.frozen or art.status in {"stale", "archived"}:
                continue
            body = (art.content_md or "").strip()
            if not body:
                continue
            header = f"### 上游已冻结阶段：{st.name}（`{st.id}` · v{art.revision}）\n"
            remaining = max_total_chars - used - len(header)
            if remaining <= 200:
                chunks.append(f"{header}（超出上游产物总预算，完整正文请查阅账本）")
                break
            if len(body) > remaining:
                body = body[: remaining - 24] + "\n\n...（已按预算截断）"
            chunk = header + body
            chunks.append(chunk)
            used += len(chunk)
        return "\n\n".join(chunks)

    def _resolve_stage_e2e_binding(
        self,
        project: ProjectConfig,
        task: TaskRecord,
        stage: StageDefinition | None = None,
    ) -> tuple[bool, str | None, str | None, list[str]]:
        self._cache_project_e2e_targets(project)
        if stage is not None and stage.enable_e2e is False:
            return False, None, None, []
        if not task.e2e_target_id:
            return False, None, None, []
        target = next((t for t in project.runtime_targets if t.id == task.e2e_target_id), None)
        if target is None:
            return False, None, None, []
        auth_id = task.e2e_auth_profile_id or target.auth_profile_id
        if auth_id and not any(a.profile_id == auth_id for a in project.auth_profiles):
            auth_id = None
        return True, target.id, auth_id, list(E2E_MCP_TOOLS)

    async def save_auth_profile(
        self,
        project_id: str,
        profile: AuthProfile,
        *,
        secret_payload: str | None = None,
    ) -> ProjectConfig:
        """保存项目级非敏感 AuthProfile 元数据；凭证/storageState 仅写入本地凭证库。"""
        project = await self.get_project(project_id)
        if secret_payload is not None and secret_payload.strip():
            if not profile.secret_ref.startswith("env:"):
                self.secret_vault.store_secret(profile.secret_ref, secret_payload.strip())
        profiles = [p for p in project.auth_profiles if p.profile_id != profile.profile_id]
        profiles.append(profile.model_copy(deep=True))
        updated = project.model_copy(update={"auth_profiles": profiles})
        return await self.ledger.save_project(updated)

    async def delete_auth_profile(self, project_id: str, profile_id: str) -> ProjectConfig:
        """删除项目级 AuthProfile 元数据并清理对应本地 vault 凭证。"""
        project = await self.get_project(project_id)
        target = next((p for p in project.auth_profiles if p.profile_id == profile_id), None)
        if target is not None and not target.secret_ref.startswith("env:"):
            self.secret_vault.delete_secret(target.secret_ref)
        profiles = [p for p in project.auth_profiles if p.profile_id != profile_id]
        updated = project.model_copy(update={"auth_profiles": profiles})
        return await self.ledger.save_project(updated)

    async def update_session_e2e_binding(
        self,
        task_id: str,
        *,
        target_id: str | None,
        auth_profile_id: str | None = None,
    ) -> TaskRecord:
        """仅更新当前会话的 E2E 运行目标与认证 Profile，绝不修改项目默认配置。"""
        task = await self.get_session(task_id)
        if not target_id:
            return await self.ledger.update_task(
                task_id,
                clear_e2e_target=True,
                clear_e2e_auth_profile=True,
            )
        project = await self.get_project(task.project_id)
        target = next((t for t in project.runtime_targets if t.id == target_id), None)
        if target is None:
            raise KeyError(f"项目 {task.project_id} 中未找到 E2E 运行目标: {target_id}")
        resolved_auth: str | None = auth_profile_id
        if resolved_auth and not any(a.profile_id == resolved_auth for a in project.auth_profiles):
            raise KeyError(f"项目 {task.project_id} 中未找到认证 Profile: {resolved_auth}")
        self._cache_project_e2e_targets(project)
        return await self.ledger.update_task(
            task_id,
            e2e_target_id=target.id,
            e2e_auth_profile_id=resolved_auth,
            clear_e2e_auth_profile=resolved_auth is None,
        )

    async def create_e2e_session(
        self,
        project_id: str,
        *,
        target_id: str,
        auth_profile_id: str | None = None,
        title: str = "E2E 端到端验收",
    ) -> TaskRecord:
        """创建专门用于端到端验收的独立会话（单阶段 GATE_VERIFY + 显式绑定 E2E 目标）。"""
        project = await self.get_project(project_id)
        target = next((t for t in project.runtime_targets if t.id == target_id), None)
        if target is None:
            raise KeyError(f"项目 {project_id} 中未找到 E2E 运行目标: {target_id}")
        e2e_stage = StageDefinition(
            id="e2e_verify",
            name="E2E 验收",
            mode=StageMode.GATE_VERIFY,
            agent_source="preset",
            agent_id="verifier",
            allow_skip=False,
            tools=["Read", "Bash"],
            allowed_tools=["Read"],
            permission_mode="default",
            enable_e2e=True,
        )
        return await self.create_session(
            project_id,
            title=title,
            requirement=f"针对运行目标 `{target.name}` ({target.id}) 执行端到端验收测试。",
            stages=[e2e_stage],
            e2e_target_id=target.id,
            e2e_auth_profile_id=auth_profile_id or target.auth_profile_id,
        )

    def _get_workspace_lock(self, project_root: str) -> asyncio.Lock:
        resolved = str(Path(project_root).resolve())
        lock = self._workspace_locks.get(resolved)
        if lock is None:
            lock = asyncio.Lock()
            self._workspace_locks[resolved] = lock
        return lock

    def _get_repo_merge_lock(self, project_root: str) -> asyncio.Lock:
        """Per-Repo Merge Lock：同仓库同时仅允许 1 个任务执行 fetch→rebase→verify→merge/push。"""
        resolved = str(Path(project_root).resolve())
        lock = self._repo_merge_locks.get(resolved)
        if lock is None:
            lock = asyncio.Lock()
            self._repo_merge_locks[resolved] = lock
        return lock

    def register_running_task(self, task_id: str, handle: asyncio.Task[object]) -> None:
        """登记当前会话在途异步执行句柄，供暂停/取消时中断。"""
        self._running_tasks[task_id] = handle

    async def _cancel_running_handle(self, task_id: str) -> None:
        handle = self._running_tasks.pop(task_id, None)
        if handle is not None and not handle.done():
            handle.cancel()
            try:
                await handle
            except (asyncio.CancelledError, Exception):
                pass

    async def reconcile_on_startup(self) -> list[TaskRecord]:
        """启动对账：将服务重启中断的运行中会话安全转为 PAUSED。"""
        return await self.ledger.reconcile_interrupted_tasks()

    # ------------------------------------------------------------------
    # 多项目管理与资产双模核验
    # ------------------------------------------------------------------

    async def probe_project_directory(self, root_path: str | Path) -> dict[str, object]:
        """导入向导 Step 1 专用探测接口：只读探测目录信息、Git 分支与资产列表（不落库）。"""
        root = Path(root_path).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(f"项目根路径不是有效目录: {root}")

        verifier = GitAssetVerifier(root)
        is_git = await verifier.is_git_repo()
        current_branch: str | None = None
        local_branches: list[str] = []
        if is_git:
            try:
                current_branch = await self.worktree_manager.get_current_branch(root)
            except Exception:
                current_branch = None
            try:
                local_branches = await self.worktree_manager.list_local_branches(root)
            except Exception:
                local_branches = []

        discovered_assets = scan_project_assets(root)
        return {
            "root_path": str(root),
            "name": root.name,
            "is_git_repo": is_git,
            "current_branch": current_branch,
            "local_branches": local_branches,
            "discovered_assets": discovered_assets,
        }

    async def get_project_branches(self, project_id: str) -> tuple[str | None, list[str]]:
        """返回指定项目的 `(current_branch, local_branches)`；非 Git 项目返回 `(None, [])`。"""
        project = await self.get_project(project_id)
        if not project.is_git_repo:
            return None, []
        current = await self.worktree_manager.get_current_branch(project.root_path)
        branches = await self.worktree_manager.list_local_branches(project.root_path)
        return current, branches

    async def register_project(
        self,
        root_path: str | Path,
        *,
        name: str | None = None,
        template: str = "default_4",
        env_overrides: dict[str, str] | None = None,
        selected_asset_links: list[AssetLink] | None = None,
        git_conventions: GitConventionConfig | None = None,
    ) -> ProjectConfig:
        """注册项目：自动检测 Git 仓库、扫描/选用 `.codebuddy/` 资产并记录初始基线。"""
        root = Path(root_path).resolve(strict=True)
        if not root.is_dir():
            raise NotADirectoryError(f"项目根路径不是有效目录: {root}")

        existing = await self.ledger.get_project_by_root(root)
        if existing is not None:
            return existing

        verifier = GitAssetVerifier(root)
        is_git = await verifier.is_git_repo()
        head_commit = await verifier.get_head_commit() if is_git else None
        scanned_links = (
            list(selected_asset_links)
            if selected_asset_links is not None
            else scan_project_assets(root)
        )

        project_id = f"proj-{uuid.uuid4().hex[:10]}"
        enriched_links: list[AssetLink] = []
        for link in scanned_links:
            resolved = ensure_within_root(root, link.rel_path)
            raw_bytes = resolved.read_bytes()
            blob_hash = compute_git_blob_sha1(raw_bytes)
            content = raw_bytes.decode("utf-8", errors="replace")

            await self.ledger.upsert_asset_baseline(
                AssetBaseline(
                    project_id=project_id,
                    asset_id=link.id,
                    rel_path=link.rel_path,
                    blob_hash=blob_hash,
                    content=content,
                )
            )
            enriched_links.append(
                link.model_copy(
                    update={
                        "baseline_commit": head_commit if is_git else None,
                        "baseline_blob_hash": blob_hash,
                    }
                )
            )

        effective_conventions = (
            git_conventions.model_copy(deep=True)
            if git_conventions is not None
            else GitConventionConfig()
        )
        config = ProjectConfig(
            project_id=project_id,
            name=name or root.name,
            root_path=str(root),
            is_git_repo=is_git,
            asset_links=enriched_links,
            stages=get_stage_template(template),
            git_conventions=effective_conventions,
            env_overrides=dict(env_overrides or {}),
        )
        return await self.ledger.save_project(config)

    async def get_project(self, project_id: str) -> ProjectConfig:
        project = await self.ledger.get_project(project_id)
        if project is None:
            raise KeyError(f"项目不存在: {project_id}")
        return project

    async def list_projects(self) -> list[ProjectConfig]:
        return await self.ledger.list_projects()

    async def delete_project(self, project_id: str) -> None:
        """从工作台移除项目配置与会话账本，仅清理隔离临时资源，绝不删除磁盘上的用户源码目录。"""
        project = await self.get_project(project_id)
        sessions = await self.ledger.list_tasks(project_id=project_id, limit=1000)

        project_root = Path(project.root_path).resolve(strict=False)
        worktrees_base = (project_root / ".autodeme" / "worktrees").resolve(strict=False)

        for sess in sessions:
            # 1. 安全清理会话跨 OS 临时目录
            try:
                self.temp_manager.cleanup_temp_dir(sess.task_id)
            except Exception:
                pass

            # 2. 安全清理属于 .autodeme/worktrees 下的 worktree 引用（绝不触碰项目源码根）
            if project.is_git_repo and sess.worktree_path and project_root.exists():
                try:
                    wt_resolved = Path(sess.worktree_path).resolve(strict=False)
                    if wt_resolved != project_root and wt_resolved.is_relative_to(worktrees_base):
                        await self.lsp_manager.shutdown_workspace(wt_resolved)
                        await self.worktree_manager.remove_worktree(
                            project_root, wt_resolved, sess.branch_name
                        )
                except Exception:
                    pass

        await self.lsp_manager.shutdown_project(project_id)

        # 3. 事务级清理 SQLite 账本中的项目与全部关联会话记录
        await self.ledger.delete_project(project_id)

    async def update_project_config(self, config: ProjectConfig) -> ProjectConfig:
        """保存自定义阶段列表、资产绑定、环境变量覆盖等项目配置。"""
        if not config.stages:
            raise ValueError("项目工作流至少需要包含一个阶段")
        stage_ids = [s.id for s in config.stages]
        if len(stage_ids) != len(set(stage_ids)):
            raise ValueError("工作流阶段 ID 不能重复")

        # 为新加入的资产链接补齐本地基线（如果文件存在且合法）
        root = Path(config.root_path).resolve(strict=True)
        existing_baselines = await self.ledger.list_asset_baselines(config.project_id)
        updated_links: list[AssetLink] = []
        for link in config.asset_links:
            if link.id not in existing_baselines:
                try:
                    resolved = ensure_within_root(root, link.rel_path)
                    if resolved.exists() and resolved.is_file():
                        raw_bytes = resolved.read_bytes()
                        blob_hash = compute_git_blob_sha1(raw_bytes)
                        await self.ledger.upsert_asset_baseline(
                            AssetBaseline(
                                project_id=config.project_id,
                                asset_id=link.id,
                                rel_path=link.rel_path,
                                blob_hash=blob_hash,
                                content=raw_bytes.decode("utf-8", errors="replace"),
                            )
                        )
                        if link.baseline_blob_hash is None:
                            link = link.model_copy(update={"baseline_blob_hash": blob_hash})
                except Exception:
                    # 越界/断链由 verify_project_assets 显式暴露，此处不吞异常语义
                    pass
            updated_links.append(link)

        return await self.ledger.save_project(
            config.model_copy(update={"asset_links": updated_links})
        )

    async def verify_project_assets(self, project_id: str) -> list[AssetGitReport]:
        """Git / 非 Git 双模资产核验。"""
        project = await self.get_project(project_id)
        verifier = GitAssetVerifier(project.root_path)
        baselines = await self.ledger.list_asset_baselines(project_id)
        return await verifier.verify_all(project.asset_links, baselines=baselines)

    async def refresh_asset_baseline(self, project_id: str, asset_id: str) -> AssetLink:
        """将指定资产的基线刷新为当前最新内容与 HEAD commit。"""
        project = await self.get_project(project_id)
        target_idx = next(
            (i for i, link in enumerate(project.asset_links) if link.id == asset_id), None
        )
        if target_idx is None:
            raise KeyError(f"项目 {project_id} 中不存在资产: {asset_id}")

        link = project.asset_links[target_idx]
        root = Path(project.root_path).resolve(strict=True)
        resolved = ensure_within_root(root, link.rel_path)
        if not resolved.exists() or not resolved.is_file():
            raise FileNotFoundError(f"资产文件不存在，无法刷新基线: {link.rel_path}")

        raw_bytes = resolved.read_bytes()
        blob_hash = compute_git_blob_sha1(raw_bytes)
        content = raw_bytes.decode("utf-8", errors="replace")

        verifier = GitAssetVerifier(root)
        head_commit = await verifier.get_head_commit() if project.is_git_repo else None

        await self.ledger.upsert_asset_baseline(
            AssetBaseline(
                project_id=project_id,
                asset_id=asset_id,
                rel_path=link.rel_path,
                blob_hash=blob_hash,
                content=content,
            )
        )

        new_link = link.model_copy(
            update={
                "baseline_commit": head_commit,
                "baseline_blob_hash": blob_hash,
            }
        )
        new_links = list(project.asset_links)
        new_links[target_idx] = new_link
        await self.ledger.save_project(project.model_copy(update={"asset_links": new_links}))
        return new_link

    # ------------------------------------------------------------------
    # 多会话与自定义阶段流转
    # ------------------------------------------------------------------

    async def create_session(
        self,
        project_id: str,
        title: str = "新会话",
        requirement: str = "",
        *,
        plan: PlanIR | None = None,
        stages: list[StageDefinition] | None = None,
        e2e_target_id: str | None = None,
        e2e_auth_profile_id: str | None = None,
    ) -> TaskRecord:
        """为项目创建独立会话：允许零表单极简秒建，创建瞬间冻结阶段定义并分配跨 OS 临时目录。"""
        project = await self.get_project(project_id)
        frozen_stages = [s.model_copy(deep=True) for s in (stages or project.stages)]
        if not frozen_stages:
            raise ValueError("创建会话失败：阶段列表不能为空")

        cleaned_title = title.strip() or "新会话"
        task_id = f"sess-{uuid.uuid4().hex[:10]}"
        temp_dir = self.temp_manager.ensure_temp_dir(task_id)

        initial_plan = (
            plan.model_copy(deep=True) if plan is not None else PlanIR(requirement=requirement)
        )
        initial_status = (
            TaskStatus.PLANNING
            if frozen_stages[0].mode == StageMode.INTERACTIVE_READONLY
            else TaskStatus.QUEUED
        )
        initial_base_branch: str | None = None
        if project.is_git_repo:
            try:
                initial_base_branch = await self.worktree_manager.get_current_branch(
                    project.root_path
                )
            except Exception:
                initial_base_branch = None
        task = TaskRecord(
            task_id=task_id,
            project_id=project.project_id,
            project_root=project.root_path,
            title=cleaned_title,
            status=initial_status,
            stages=frozen_stages,
            current_stage_index=0,
            branch_strategy=BranchStrategy.NEW_BRANCH,
            base_branch=initial_base_branch,
            target_branch=None,
            temp_dir=str(temp_dir),
            auto_titled=cleaned_title not in DEFAULT_SESSION_TITLES,
            plan=initial_plan,
            mounted_ref_repo_ids=[r.id for r in project.reference_repos],
            e2e_target_id=e2e_target_id,
            e2e_auth_profile_id=e2e_auth_profile_id,
        )
        return await self.ledger.create_task(task)

    async def update_session_branch_config(
        self,
        task_id: str,
        *,
        branch_strategy: BranchStrategy,
        target_branch: str | None = None,
        base_branch: str | None = None,
    ) -> TaskRecord:
        """微调会话的分支策略、基线分支与目标分支（仅在进入实施阶段锁定前允许修改）。"""
        task = await self.get_session(task_id)
        if task.branch_locked:
            raise RuntimeError(f"会话 {task_id} 已进入实施阶段，分支策略与名称已锁定")
        cleaned_target = (target_branch or "").strip() or None
        cleaned_base = (base_branch or "").strip() or None
        return await self.ledger.update_task(
            task_id,
            branch_strategy=branch_strategy,
            target_branch=cleaned_target,
            base_branch=cleaned_base,
        )

    async def rename_session(self, task_id: str, new_title: str) -> TaskRecord:
        """手动重命名会话标题。"""
        cleaned = new_title.strip()
        if not cleaned:
            raise ValueError("会话标题不能为空")
        return await self.ledger.update_task_title(task_id, cleaned, auto_titled=True)

    async def update_session_focus_paths(
        self,
        task_id: str,
        focus_paths: list[str],
    ) -> TaskRecord:
        """更新会话可选的优先关注模块/文件路径（仅在方案冻结前允许修改）。"""
        task = await self.get_session(task_id)
        if task.snapshot is not None:
            raise RuntimeError(f"会话 {task_id} 方案已冻结，禁止再修改关联模块/文件")
        root = Path(task.project_root).resolve(strict=True)
        normalized: list[str] = []
        for raw_path in focus_paths:
            cleaned = raw_path.strip()
            if not cleaned:
                continue
            resolved = ensure_within_root(root, cleaned)
            rel = resolved.relative_to(root).as_posix()
            if rel and rel != "." and rel not in normalized:
                normalized.append(rel)
        updated_plan = task.plan.model_copy(update={"focus_paths": normalized})
        return await self.ledger.update_task(task_id, plan=updated_plan)

    async def generate_session_metadata(
        self,
        task_id: str,
        first_requirement: str,
    ) -> TaskRecord:
        """极轻无工具单轮请求生成 title/type/scope/slug，按规范渲染分支名与 Commit 草稿。"""
        task = await self.get_session(task_id)
        if task.auto_titled or task.title.strip() not in DEFAULT_SESSION_TITLES:
            return task

        cleaned_req = first_requirement.strip()
        if not cleaned_req:
            return task

        project = await self.ledger.get_project(task.project_id) if task.project_id else None
        conventions = project.git_conventions if project is not None else GitConventionConfig()
        allowed_types = list(conventions.allowed_types) or [
            "feat",
            "fix",
            "refactor",
            "docs",
            "test",
            "chore",
        ]

        fallback_title = _fallback_session_title(cleaned_req)
        default_type = "feat" if "feat" in allowed_types else allowed_types[0]
        final_title = fallback_title
        final_type = default_type
        final_scope = ""
        final_slug = "task"

        try:
            lang_hint = "中文" if conventions.commit_language == "zh" else "英文"
            req = CompiledNodeRequest(
                node_id="__title__",
                cwd=task.project_root,
                model="auto",
                system_prompt=(
                    "你是开发会话元数据生成器。请根据用户的开发需求输出一个合法的 JSON 对象，"
                    "包含字段：title（6~16字简洁短标题）、"
                    f"type（必须从 {allowed_types} 中选一个）、"
                    "scope（简短英文模块名，无则返回空字符串）、"
                    "slug（小写英文与连字符短标识，如 coupon-approval）。"
                    f"title 使用{lang_hint}。只输出 JSON 对象本身。"
                ),
                task_prompt=f"请为以下开发需求生成会话元数据 JSON：\n{cleaned_req[:500]}",
                tools=[],
                allowed_tools=[],
                disallowed_tools=["Read", "Write", "Edit", "MultiEdit", "Bash", "Glob", "Grep"],
                permission_mode="plan",
                max_turns=1,
                allowed_read_roots=[task.project_root],
                allowed_write_paths=[],
                allowed_temp_paths=[],
                forbidden_paths=[],
                env=self.compiler._build_clean_env(
                    (await self.resolve_effective_endpoint_env(project, task))[0]
                ),
                setting_sources=None,
                persist_session=False,
            )
            out = await self.runner.run_node(req)
            if out.ok and out.summary:
                raw_summary = out.summary.strip()
                # 兼容纯文本短标题（非 JSON）的旧 FakeRunner / 简单模型输出
                if "{" in raw_summary and "}" in raw_summary:
                    final_title, final_type, final_scope, final_slug = parse_metadata_response(
                        raw_summary,
                        allowed_types=allowed_types,
                        fallback_text=cleaned_req,
                    )
                else:
                    candidate = _sanitize_generated_title(raw_summary)
                    if (
                        candidate
                        and candidate not in _FALLBACK_INVALID_TITLES
                        and 2 <= len(candidate) <= 24
                    ):
                        final_title = candidate
                    _, final_type, final_scope, final_slug = parse_metadata_response(
                        "",
                        allowed_types=allowed_types,
                        fallback_text=cleaned_req,
                    )
                    if (
                        candidate
                        and candidate not in _FALLBACK_INVALID_TITLES
                        and 2 <= len(candidate) <= 24
                    ):
                        final_title = candidate
        except Exception:
            final_title, final_type, final_scope, final_slug = parse_metadata_response(
                "",
                allowed_types=allowed_types,
                fallback_text=cleaned_req,
            )

        commit_draft = render_commit_message(
            conventions.commit_template,
            change_type=final_type,
            scope=final_scope,
            subject=final_title,
        )
        new_target_branch: str | None = task.target_branch
        if task.branch_strategy == BranchStrategy.NEW_BRANCH and not task.branch_locked:
            new_target_branch = render_branch_name(
                conventions.branch_template,
                change_type=final_type,
                slug=final_slug,
                task_id=task.task_id,
            )

        try:
            await self.ledger.update_task_title(task_id, final_title, auto_titled=True)
            return await self.ledger.update_task(
                task_id,
                target_branch=new_target_branch,
                commit_type=final_type,
                commit_scope=final_scope,
                commit_subject=final_title,
                commit_draft=commit_draft,
            )
        except Exception:
            return task

    async def save_session_commit_draft(
        self,
        task_id: str,
        *,
        commit_type: str,
        commit_scope: str = "",
        commit_subject: str,
        commit_ticket: str = "",
        commit_body: str = "",
    ) -> TaskRecord:
        """持久化结构化 Commit 草稿字段（不触发提交）。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        rendered = render_commit_message(
            project.git_conventions.commit_template,
            change_type=commit_type,
            scope=commit_scope,
            subject=commit_subject,
            ticket=commit_ticket,
            body=commit_body,
        )
        return await self.ledger.update_task(
            task_id,
            commit_type=commit_type.strip() or "feat",
            commit_scope=commit_scope.strip(),
            commit_subject=commit_subject.strip(),
            commit_ticket=commit_ticket.strip(),
            commit_body=commit_body.strip(),
            commit_draft=rendered,
        )

    async def generate_session_title(
        self,
        task_id: str,
        first_requirement: str,
    ) -> TaskRecord:
        """兼容旧调用签名：转发至 generate_session_metadata。"""
        return await self.generate_session_metadata(task_id, first_requirement)

    async def get_session(self, task_id: str) -> TaskRecord:
        task = await self.ledger.get_task(task_id)
        if task is None:
            raise KeyError(f"会话不存在: {task_id}")
        return task

    async def list_sessions(
        self,
        project_id: str | None = None,
        *,
        limit: int = 50,
    ) -> list[TaskRecord]:
        return await self.ledger.list_tasks(project_id=project_id, limit=limit)

    def _stage_to_node_spec(
        self,
        stage: StageDefinition,
        *,
        allowed_write_paths: list[str],
        agent_asset: ParsedAsset,
        task_model_override: str | None = None,
        endpoint_default_model: str | None = None,
    ) -> NodeSpec:
        """将阶段定义转换为编译器消费的 NodeSpec，并吸收项目 Agent Frontmatter 默认设置。"""
        tools = list(stage.tools)
        if stage.agent_source == "project" and agent_asset.tools:
            tools = list(agent_asset.tools)
        disallowed = list(dict.fromkeys([*stage.disallowed_tools, *agent_asset.disallowed_tools]))
        # 模型优先级：阶段显式非 auto > 会话覆盖 > 端点默认非 auto > Agent 定义 > "auto"
        candidates = [
            stage.model if stage.model and stage.model != "auto" else None,
            task_model_override if task_model_override and task_model_override != "auto" else None,
            endpoint_default_model
            if endpoint_default_model and endpoint_default_model != "auto"
            else None,
            agent_asset.model or None,
        ]
        model = next((c for c in candidates if c), "auto")
        max_turns = agent_asset.max_turns or stage.max_turns
        permission_mode = agent_asset.permission_mode or stage.permission_mode

        return NodeSpec(
            id=stage.id,
            role=stage.name,
            agent_asset_id=agent_asset.id,
            rule_asset_ids=[b.asset_id for b in stage.rule_bindings],
            skill_asset_ids=[b.asset_id for b in stage.skill_bindings],
            rule_bindings=[b.model_copy(deep=True) for b in stage.rule_bindings],
            skill_bindings=[b.model_copy(deep=True) for b in stage.skill_bindings],
            model=model,
            tools=tools,
            allowed_tools=list(stage.allowed_tools),
            disallowed_tools=disallowed,
            permission_mode=permission_mode,
            allowed_write_paths=list(allowed_write_paths),
            max_turns=max_turns,
            enable_lsp=stage.enable_lsp,
            enable_db=stage.enable_db,
            enable_e2e=stage.enable_e2e,
        )

    async def _collect_stage_assets(
        self,
        project: ProjectConfig,
        stage: StageDefinition,
    ) -> tuple[ParsedAsset, dict[str, ParsedAsset]]:
        """解析并核验某个阶段依赖的 Agent、Rules 与 Skills，发现断链/越界直接抛错。"""
        link_map = {link.id: link for link in project.asset_links}
        required_links: list[AssetLink] = []

        # 1. Agent 资产
        preset_agent: ParsedAsset | None = None
        if stage.agent_source == "preset":
            preset_agent = get_preset_agent(stage.agent_id)
        else:
            if stage.agent_id not in link_map:
                raise KeyError(f"项目 {project.project_id} 中未找到项目 Agent: {stage.agent_id}")
            required_links.append(link_map[stage.agent_id])

        # 2. Rules & Skills 绑定
        for binding in [*stage.rule_bindings, *stage.skill_bindings]:
            if binding.asset_id not in link_map:
                raise KeyError(f"项目 {project.project_id} 中未找到绑定资产: {binding.asset_id}")
            link = link_map[binding.asset_id]
            if all(existing.id != link.id for existing in required_links):
                required_links.append(link)

        # 3. 核验所有文件型资产
        verifier = GitAssetVerifier(project.root_path)
        resolver = AssetResolver(project.root_path)
        baselines = await self.ledger.list_asset_baselines(project.project_id)
        reports = await verifier.verify_all(required_links, baselines=baselines)
        report_map = {r.id: r for r in reports}

        broken = [
            r
            for r in reports
            if r.state in {GitVerifyState.BROKEN_LINK, GitVerifyState.OUT_OF_BOUNDS}
        ]
        if broken:
            details = "; ".join(f"{r.id}({r.state.value}): {r.error}" for r in broken)
            raise RuntimeError(f"资产链接校验未通过，拒绝执行阶段 {stage.id}: {details}")

        parsed: dict[str, ParsedAsset] = {}
        for link in required_links:
            parsed[link.id] = resolver.load_asset(link, git_state=report_map[link.id].state)

        if preset_agent is not None:
            parsed[preset_agent.id] = preset_agent
            agent_asset = preset_agent
        else:
            agent_asset = parsed[stage.agent_id]

        return agent_asset, parsed

    @staticmethod
    def _format_knowledge_cards_index(
        cards: list[KnowledgeCard],
        *,
        max_chars: int = 2000,
    ) -> str:
        """按渐进式披露构造参考知识卡片索引（仅标题/globs/路径/简短摘要，不内联全文）。"""
        if not cards:
            return ""
        header = "## 参考知识卡片索引（alwaysApply=false，请按需 Read 对应路径，避免盲目重扫 V1）\n"
        lines: list[str] = [header]
        used = len(header)
        for card in cards:
            globs_text = ", ".join(card.globs) if card.globs else "通用"
            summary_hint = ""
            if card.summary.strip():
                short = " ".join(card.summary.split())[:100]
                summary_hint = f" — {short}"
            entry = f"- **{card.title}**（globs: `{globs_text}`）→ `{card.file_path}`{summary_hint}"
            if used + len(entry) + 1 > max_chars:
                if len(lines) == 1:
                    lines.append(entry[: max(0, max_chars - used - 1)])
                break
            lines.append(entry)
            used += len(entry) + 1
        return "\n".join(lines)

    async def promote_artifact_to_knowledge_card(
        self,
        task_id: str,
        stage_id: str,
        *,
        title: str,
        globs: list[str] | None = None,
    ) -> KnowledgeCard:
        """将指定阶段（如 req / plan）产物显式沉淀为账本数据目录下的可复用参考知识卡片。"""
        task = await self.get_session(task_id)
        artifact = task.artifacts.get(stage_id)
        if artifact is None or not (artifact.content_md or artifact.summary).strip():
            raise ValueError(f"阶段 {stage_id} 暂无可沉淀的产物内容")
        clean_title = title.strip() or f"{task.title} · {stage_id}"
        clean_globs = list(dict.fromkeys(g.strip() for g in (globs or []) if g.strip()))
        content_md = artifact.content_md.strip() or artifact.summary.strip()
        summary = artifact.summary.strip()
        if not summary:
            summary = " ".join(content_md.split())[:200]
        card_id = f"kc_{uuid.uuid4().hex[:10]}"
        card = KnowledgeCard(
            card_id=card_id,
            project_id=task.project_id,
            title=clean_title,
            globs=clean_globs,
            source_task_id=task.task_id,
            source_stage_id=stage_id,
            summary=summary,
        )
        return await self.ledger.save_knowledge_card(card, content_md)

    async def list_knowledge_cards(self, project_id: str) -> list[KnowledgeCard]:
        """列出指定项目下的参考知识卡片。"""
        return await self.ledger.list_knowledge_cards(project_id)

    async def delete_knowledge_card(self, card_id: str) -> None:
        """删除指定的参考知识卡片及其本地 Markdown 文件。"""
        await self.ledger.delete_knowledge_card(card_id)

    async def run_stage_turn(
        self,
        task_id: str,
        user_message: str,
        *,
        plan_update: PlanIR | None = None,
        focus_paths_update: list[str] | None = None,
        artifact_title: str | None = None,
    ) -> TaskRecord:
        """对话对齐阶段：以只读独立 Session 执行单轮对齐，持久化消息并更新 StageArtifact。"""
        task = await self.get_session(task_id)
        stage = task.current_stage
        if stage is None:
            raise RuntimeError(f"会话 {task_id} 已无待执行阶段")
        if stage.mode != StageMode.INTERACTIVE_READONLY:
            raise RuntimeError(
                f"当前阶段 {stage.id} 模式为 {stage.mode.value}，不支持对话对齐 run_stage_turn"
            )

        project = await self.get_project(task.project_id)

        if plan_update is not None:
            if task.snapshot is not None:
                raise RuntimeError(f"会话 {task_id} 方案已冻结，禁止再修改 Plan IR")
            task = await self.ledger.update_task(task_id, plan=plan_update)

        if focus_paths_update is not None:
            task = await self.update_session_focus_paths(task_id, focus_paths_update)

        # 若为极简秒建的空白会话，首条用户消息自动回填至 PlanIR.requirement
        if task.snapshot is None and not task.plan.requirement.strip() and user_message.strip():
            task = await self.ledger.update_task(
                task_id,
                plan=task.plan.model_copy(update={"requirement": user_message.strip()}),
            )

        effective_temp_dir = task.temp_dir
        if not effective_temp_dir:
            effective_temp_dir = str(self.temp_manager.ensure_temp_dir(task_id))
            task = await self.ledger.update_task(task_id, temp_dir=effective_temp_dir)

        await self.ledger.append_message(
            task_id,
            ChatMessage(role="user", stage_id=stage.id, content=user_message),
        )

        try:
            agent_asset, parsed_assets = await self._collect_stage_assets(project, stage)
        except Exception as exc:
            await self.ledger.update_task(
                task_id,
                status=TaskStatus.BLOCKED,
                error_message=str(exc),
            )
            return await self.get_session(task_id)

        ep_env, ep_obj = await self.resolve_effective_endpoint_env(project, task)
        node_spec = self._stage_to_node_spec(
            stage,
            allowed_write_paths=[],
            agent_asset=agent_asset,
            task_model_override=task.model_override,
            endpoint_default_model=ep_obj.default_model if ep_obj else None,
        )
        verifier = GitAssetVerifier(project.root_path)
        git_head = await verifier.get_head_commit() if project.is_git_repo else None

        # 临时只读快照（不写入不可变冻结字段）
        db_profile_id, db_access_mode, db_tools = self._resolve_stage_db_binding(
            project, task, stage
        )
        e2e_enabled, e2e_target_id, e2e_auth_profile_id, e2e_tools = (
            self._resolve_stage_e2e_binding(project, task, stage)
        )
        mounted_refs = self._resolve_mounted_reference_repos(project, task)
        temp_snapshot = FrozenSnapshot(
            project_root=project.root_path,
            execution_cwd=project.root_path,
            temp_dir=effective_temp_dir,
            git_head=git_head,
            plan=task.plan.model_copy(deep=True),
            acceptance_commands=merge_acceptance_commands(
                project.acceptance_commands,
                task.plan.acceptance_commands,
            ),
            assets=parsed_assets,
            nodes={node_spec.id: node_spec},
            lsp_enabled=self._resolve_stage_lsp_enabled(project, stage),
            lsp_tools=list(LSP_MCP_TOOL_NAMES)
            if self._resolve_stage_lsp_enabled(project, stage)
            else [],
            reference_repos=mounted_refs,
            db_profile_id=db_profile_id,
            db_access_mode=db_access_mode,
            db_tools=db_tools,
            e2e_enabled=e2e_enabled,
            e2e_target_id=e2e_target_id,
            e2e_auth_profile_id=e2e_auth_profile_id,
            e2e_tools=e2e_tools,
        )

        # 预置持久会话产物目录阶段模板（与账本同生命周期，关机重启不丢且不污染业务仓库）
        task_artifacts_root = self.ledger.get_task_artifacts_dir(task_id)
        tpl_bundle = prepare_stage_templates(
            task_artifacts_root,
            stage.id,
            revision=task.current_revision,
            mode=stage.mode.value,
            stage_name=stage.name,
        )
        # 仅放行 Write/Edit 到本阶段精确产物模板文件；业务仓库保持只读
        artifact_write_files = list(tpl_bundle.allowed_write_paths)
        if artifact_write_files:
            if "Write" not in node_spec.tools:
                node_spec.tools.append("Write")
            if "Edit" not in node_spec.tools:
                node_spec.tools.append("Edit")
            node_spec.disallowed_tools = [
                t for t in node_spec.disallowed_tools if t not in {"Write", "Edit"}
            ]
            temp_snapshot.nodes[node_spec.id] = node_spec

        # 透传上游已冻结阶段完整产物正文 + 本阶段最新草稿 + 隔离模板路径 + 本轮用户输入
        self._cache_project_lsp_config(project)
        self._cache_reference_repos(project.root_path, project, mounted_refs)
        existing_artifact = task.artifacts.get(stage.id)
        prompt_parts = [f"当前阶段：{stage.name}（{stage.id}，业务仓库严格只读）"]
        upstream_md = self._format_upstream_frozen_artifacts(task)
        if upstream_md:
            prompt_parts.append(f"## 上游已冻结阶段产物（只读输入）\n\n{upstream_md}")
        knowledge_cards = await self.ledger.list_knowledge_cards(project.project_id)
        if knowledge_cards:
            kc_index = self._format_knowledge_cards_index(knowledge_cards, max_chars=2000)
            if kc_index:
                prompt_parts.append(kc_index)
        if existing_artifact and existing_artifact.content_md:
            prompt_parts.append(f"当前阶段已有产物草稿：\n{existing_artifact.content_md}")
        prompt_parts.append(format_template_prompt_hint(tpl_bundle))
        prompt_parts.append(f"用户本轮输入：\n{user_message}")
        self.ledger.append_debug_event(
            task_id,
            "stage_start",
            node_id=stage.id,
            payload={
                "mode": stage.mode.value,
                "model": node_spec.model,
                "endpoint_id": ep_obj.endpoint_id if ep_obj else None,
                "tools": node_spec.tools,
                "allowed_artifact_files": artifact_write_files,
                "max_turns": node_spec.max_turns,
            },
        )
        self.record_progress(
            task_id,
            node_id=stage.id,
            kind="stage_start",
            message=f"开始阶段 {stage.name}（只读）",
        )
        compiled = self.compiler.compile(
            temp_snapshot,
            node_spec.id,
            task_prompt="\n\n".join(prompt_parts),
            upstream_receipts=task.receipts[-3:],
            env_overrides=ep_env,
            temp_dir=effective_temp_dir,
            allowed_artifact_files=artifact_write_files,
        )

        out = await self.runner.run_node(compiled)
        self.record_progress(
            task_id,
            node_id=stage.id,
            kind="stage_end",
            message=(f"阶段 {stage.name} 执行完成" if out.ok else f"阶段 {stage.name} 执行失败"),
            turn=out.num_turns,
            detail=out.error or out.summary,
        )
        log_path = self.ledger.write_node_log(task_id, stage.id, out.raw_log)
        self.ledger.append_debug_event(
            task_id,
            "stage_end",
            node_id=stage.id,
            payload={
                "ok": out.ok,
                "model": node_spec.model,
                "num_turns": out.num_turns,
                "session_id": out.session_id,
                "blocked_writes": out.blocked_writes,
                "log_path": log_path,
                "error": out.error,
            },
        )
        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=stage.id,
                status="ok" if out.ok else "failed",
                summary=out.summary,
                session_id=out.session_id,
                blocked_writes=out.blocked_writes,
                log_path=log_path,
            ),
        )

        if not out.ok:
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.WAITING_INPUT,
                error_message=out.error or f"只读阶段 {stage.id} 执行失败",
            )

        resolved_tpl = resolve_stage_artifact(
            tpl_bundle,
            final_text=out.final_text or out.summary,
            extract_fallback_plan_ir=(
                (lambda txt: p.model_dump() if (p := extract_plan_ir_block(txt, task.plan)) else {})
                if (stage.id == "plan" or stage.agent_id == "architect")
                else None
            ),
        )
        full_content = resolved_tpl.content_md or out.final_text or out.summary
        await self.ledger.append_message(
            task_id,
            ChatMessage(role="assistant", stage_id=stage.id, content=full_content),
        )

        prev_md = existing_artifact.content_md if existing_artifact else ""
        merged_md = f"{prev_md}\n\n{full_content}".strip() if prev_md else full_content

        # 设计阶段优先从隔离目录 plan_ir.json 合并范围（兜底从回复中的 json:plan_ir 解析）
        artifact_plan = task.plan.model_copy(deep=True)
        if stage.id == "plan" or stage.agent_id == "architect":
            if resolved_tpl.plan_ir_error:
                self.ledger.append_debug_event(
                    task_id,
                    "plan_ir_error",
                    node_id=stage.id,
                    payload={"error": resolved_tpl.plan_ir_error, "path": tpl_bundle.plan_ir_path},
                )
            elif resolved_tpl.plan_ir_updates:
                updates = {
                    k: v
                    for k, v in resolved_tpl.plan_ir_updates.items()
                    if k in {"summary", "target_files", "forbidden_paths", "acceptance_commands"}
                }
                if updates:
                    artifact_plan = task.plan.model_copy(update=updates)
                    self.ledger.append_debug_event(
                        task_id,
                        "plan_ir_parsed",
                        node_id=stage.id,
                        payload={"source": resolved_tpl.source, "updates": updates},
                    )
                    if task.snapshot is None:
                        await self.ledger.update_task(task_id, plan=artifact_plan)

        await self.ledger.save_stage_artifact(
            task_id,
            StageArtifact(
                stage_id=stage.id,
                title=artifact_title
                or (existing_artifact.title if existing_artifact else stage.name),
                summary=out.summary,
                content_md=merged_md,
                plan_ir=artifact_plan,
                frozen=False,
            ),
        )

        return await self.ledger.update_task(
            task_id,
            status=TaskStatus.AWAITING_APPROVAL,
            clear_error=True,
        )

    async def skip_current_stage(self, task_id: str) -> TaskRecord:
        """跳过当前阶段（仅当阶段声明 allow_skip=True 时允许）。"""
        task = await self.get_session(task_id)
        stage = task.current_stage
        if stage is None:
            raise RuntimeError(f"会话 {task_id} 已无待执行阶段")
        if not stage.allow_skip:
            raise RuntimeError(f"阶段 {stage.id}（{stage.name}）不允许跳过（allow_skip=False）")

        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=stage.id,
                status="ok",
                summary=f"已跳过可选阶段：{stage.name}",
            ),
        )
        next_idx = task.current_stage_index + 1
        if next_idx >= len(task.stages):
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.DONE,
                current_stage_index=next_idx,
                clear_error=True,
            )

        next_stage = task.stages[next_idx]
        next_status = (
            TaskStatus.PLANNING
            if next_stage.mode == StageMode.INTERACTIVE_READONLY
            else TaskStatus.AWAITING_APPROVAL
        )
        return await self.ledger.update_task(
            task_id,
            status=next_status,
            current_stage_index=next_idx,
            clear_error=True,
        )

    async def freeze_and_advance(
        self,
        task_id: str,
        *,
        plan_override: PlanIR | None = None,
        scaffold_fn: ScaffoldFn | None = None,
        gates: list[GateFn] | None = None,
        task_prompt: str | None = None,
        auto_run_verify: bool = True,
    ) -> TaskRecord:
        """冻结当前阶段产物并推进到下一阶段。

        - 若进入 interactive_readonly：切换阶段并等待对话对齐。
        - 若进入 autonomous_write：核验资产 -> 冻结不可变快照与只读资产目录 ->
          Git 创建独立 worktree / 非 Git 获取路径分片锁与写前备份 ->
          丢弃上游聊天废话，启动全新独立 Session 实施 -> 可选自动衔接 gate_verify。
        - 若进入 gate_verify：自动执行确定性硬闸门（任一失败转 BLOCKED，绝不静默成功）。
        - 若进入 git_action：停在 AWAITING_APPROVAL 等待人工显式授权提交。
        """
        task = await self.get_session(task_id)
        current_stage = task.current_stage
        if current_stage is None:
            raise RuntimeError(f"会话 {task_id} 已完成所有阶段")

        project = await self.get_project(task.project_id)

        if plan_override is not None:
            if task.snapshot is not None:
                raise RuntimeError(f"会话 {task_id} 方案已冻结，禁止再覆盖 Plan IR")
            task = await self.ledger.update_task(task_id, plan=plan_override)

        # 冻结当前阶段产物
        cur_art = task.artifacts.get(current_stage.id)
        frozen_art = (
            cur_art.model_copy(
                update={
                    "frozen": True,
                    "status": "frozen",
                    "revision": task.current_revision,
                    "plan_ir": task.plan.model_copy(deep=True),
                }
            )
            if cur_art is not None
            else StageArtifact(
                stage_id=current_stage.id,
                revision=task.current_revision,
                status="frozen",
                title=current_stage.name,
                summary=task.plan.summary or task.plan.requirement,
                content_md=task.plan.summary or task.plan.requirement,
                plan_ir=task.plan.model_copy(deep=True),
                frozen=True,
            )
        )
        await self.ledger.save_stage_artifact(task_id, frozen_art)

        next_idx = task.current_stage_index + 1
        if next_idx >= len(task.stages):
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.DONE,
                current_stage_index=next_idx,
                clear_error=True,
            )

        next_stage = task.stages[next_idx]
        task = await self.ledger.update_task(
            task_id,
            current_stage_index=next_idx,
            clear_error=True,
        )

        if next_stage.mode == StageMode.INTERACTIVE_READONLY:
            return await self.ledger.update_task(task_id, status=TaskStatus.PLANNING)

        if next_stage.mode == StageMode.AUTONOMOUS_WRITE:
            return await self._execute_autonomous_write_stage(
                task_id=task_id,
                project=project,
                stage=next_stage,
                scaffold_fn=scaffold_fn,
                gates=gates,
                task_prompt=task_prompt,
                auto_run_verify=auto_run_verify,
            )

        if next_stage.mode == StageMode.GATE_VERIFY:
            return await self._execute_gate_verify_stage(
                task_id=task_id,
                project=project,
                stage=next_stage,
                gates=gates,
            )

        if next_stage.mode == StageMode.GIT_ACTION:
            return await self.ledger.update_task(task_id, status=TaskStatus.AWAITING_APPROVAL)

        raise RuntimeError(f"不支持的阶段模式: {next_stage.mode}")

    async def _execute_autonomous_write_stage(
        self,
        *,
        task_id: str,
        project: ProjectConfig,
        stage: StageDefinition,
        scaffold_fn: ScaffoldFn | None,
        gates: list[GateFn] | None,
        task_prompt: str | None,
        auto_run_verify: bool,
    ) -> TaskRecord:
        task = await self.get_session(task_id)
        # 进入自主实施阶段立即锁定分支策略与目标分支名
        if not task.branch_locked:
            task = await self.ledger.update_task(task_id, branch_locked=True)
        # 后台默认边界：未显式收窄 target_files 时，默认允许写工作区（["."]）+ 跨 OS 临时目录
        write_paths = list(task.plan.target_files) if task.plan.target_files else ["."]

        effective_temp_dir = task.temp_dir or str(self.temp_manager.ensure_temp_dir(task_id))
        if task.temp_dir != effective_temp_dir:
            task = await self.ledger.update_task(task_id, temp_dir=effective_temp_dir)

        # 1. 核验并收集阶段资产
        try:
            agent_asset, parsed_assets = await self._collect_stage_assets(project, stage)
        except Exception as exc:
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.BLOCKED,
                error_message=str(exc),
            )

        # 2. 冻结文件资产到只读快照目录（按 revision 隔离，确保旧修订版只读快照永不被篡改）
        snapshot_assets_dir = (
            Path(project.root_path)
            / ".autodeme"
            / "snapshots"
            / task_id
            / f"rev-{task.current_revision}"
            / "assets"
        )
        freeze_assets_to_dir(project.root_path, parsed_assets, snapshot_assets_dir)

        verifier = GitAssetVerifier(project.root_path)
        git_head = await verifier.get_head_commit() if project.is_git_repo else None

        async def _run_in_isolated_workspace(
            execution_cwd: str,
            *,
            worktree_path: str | None = None,
            branch_name: str | None = None,
            backup_dir: str | None = None,
        ) -> TaskRecord:
            fresh_task = await self.get_session(task_id)
            ep_env, ep_obj = await self.resolve_effective_endpoint_env(project, fresh_task)
            node_spec = self._stage_to_node_spec(
                stage,
                allowed_write_paths=write_paths,
                agent_asset=agent_asset,
                task_model_override=fresh_task.model_override,
                endpoint_default_model=ep_obj.default_model if ep_obj else None,
            )
            db_profile_id, db_access_mode, db_tools = self._resolve_stage_db_binding(
                project, fresh_task, stage
            )
            e2e_enabled, e2e_target_id, e2e_auth_profile_id, e2e_tools = (
                self._resolve_stage_e2e_binding(project, fresh_task, stage)
            )
            mounted_refs = self._resolve_mounted_reference_repos(project, fresh_task)
            if fresh_task.snapshot is None:
                parent_rev = (
                    fresh_task.snapshot_history[-1].revision
                    if fresh_task.snapshot_history
                    else None
                )
                snapshot = FrozenSnapshot(
                    revision=fresh_task.current_revision,
                    parent_revision=parent_rev,
                    reason="rewind" if parent_rev is not None else "initial",
                    project_root=project.root_path,
                    execution_cwd=execution_cwd,
                    snapshot_assets_dir=str(snapshot_assets_dir.resolve()),
                    temp_dir=effective_temp_dir,
                    git_head=git_head,
                    plan=fresh_task.plan.model_copy(deep=True),
                    acceptance_commands=merge_acceptance_commands(
                        project.acceptance_commands,
                        fresh_task.plan.acceptance_commands,
                    ),
                    assets=parsed_assets,
                    nodes={node_spec.id: node_spec},
                    lsp_enabled=self._resolve_stage_lsp_enabled(project, stage),
                    lsp_tools=(
                        list(LSP_MCP_TOOL_NAMES)
                        if self._resolve_stage_lsp_enabled(project, stage)
                        else []
                    ),
                    reference_repos=mounted_refs,
                    db_profile_id=db_profile_id,
                    db_access_mode=db_access_mode,
                    db_tools=db_tools,
                    e2e_enabled=e2e_enabled,
                    e2e_target_id=e2e_target_id,
                    e2e_auth_profile_id=e2e_auth_profile_id,
                    e2e_tools=e2e_tools,
                )
                fresh_task = await self.ledger.update_task(
                    task_id,
                    status=TaskStatus.FROZEN,
                    snapshot=snapshot,
                    worktree_path=worktree_path,
                    branch_name=branch_name,
                    backup_dir=backup_dir,
                    temp_dir=effective_temp_dir,
                )
            elif fresh_task.snapshot.revision < fresh_task.current_revision:
                # 回退上游后重新冻结的新修订版快照：保留旧快照至 snapshot_history，写新修订版
                old_snap = fresh_task.snapshot.model_copy(deep=True)
                new_history = [*fresh_task.snapshot_history, old_snap]
                snapshot = FrozenSnapshot(
                    revision=fresh_task.current_revision,
                    parent_revision=old_snap.revision,
                    reason="rewind",
                    project_root=project.root_path,
                    execution_cwd=execution_cwd,
                    snapshot_assets_dir=str(snapshot_assets_dir.resolve()),
                    temp_dir=effective_temp_dir,
                    git_head=git_head,
                    plan=fresh_task.plan.model_copy(deep=True),
                    acceptance_commands=merge_acceptance_commands(
                        project.acceptance_commands,
                        fresh_task.plan.acceptance_commands,
                    ),
                    assets=parsed_assets,
                    nodes={node_spec.id: node_spec},
                    lsp_enabled=self._resolve_stage_lsp_enabled(project, stage),
                    lsp_tools=(
                        list(LSP_MCP_TOOL_NAMES)
                        if self._resolve_stage_lsp_enabled(project, stage)
                        else []
                    ),
                    reference_repos=mounted_refs,
                    db_profile_id=db_profile_id,
                    db_access_mode=db_access_mode,
                    db_tools=db_tools,
                    e2e_enabled=e2e_enabled,
                    e2e_target_id=e2e_target_id,
                    e2e_auth_profile_id=e2e_auth_profile_id,
                    e2e_tools=e2e_tools,
                )
                fresh_task = await self.ledger.update_task(
                    task_id,
                    status=TaskStatus.FROZEN,
                    snapshot=snapshot,
                    allow_snapshot_replace=True,
                    snapshot_history=new_history,
                    worktree_path=worktree_path,
                    branch_name=branch_name,
                    backup_dir=backup_dir,
                    temp_dir=effective_temp_dir,
                )
            else:
                snapshot = fresh_task.snapshot
                fresh_task = await self.ledger.update_task(
                    task_id,
                    status=TaskStatus.FROZEN,
                    worktree_path=worktree_path,
                    branch_name=branch_name,
                    backup_dir=backup_dir,
                    temp_dir=effective_temp_dir,
                )

            # 3. 可选确定性骨架生成
            scaffold_artifacts: list[str] = []
            if scaffold_fn is not None:
                try:
                    sc_res = scaffold_fn(snapshot)
                    scaffold_artifacts = sc_res if isinstance(sc_res, list) else await sc_res
                except Exception as exc:
                    return await self.ledger.update_task(
                        task_id,
                        status=TaskStatus.FAILED,
                        error_message=f"骨架生成失败: {exc}",
                    )

            # 4. 启动全新独立写 Session（注入冻结快照、上游冻结产物与结构化小回执）
            self._cache_project_lsp_config(project)
            self._cache_reference_repos(execution_cwd, project, snapshot.reference_repos)
            await self.ledger.update_task(task_id, status=TaskStatus.IMPLEMENTING)
            base_prompt = (
                task_prompt
                or f"请严格按照冻结的 Plan IR 在工作区完成实现：{fresh_task.plan.requirement}"
            )
            upstream_md = self._format_upstream_frozen_artifacts(fresh_task)
            effective_prompt = (
                f"{base_prompt}\n\n## 上游已冻结阶段产物（设计依据）\n\n{upstream_md}"
                if upstream_md
                else base_prompt
            )
            self.ledger.append_debug_event(
                task_id,
                "stage_start",
                node_id=stage.id,
                payload={
                    "mode": stage.mode.value,
                    "model": node_spec.model,
                    "endpoint_id": ep_obj.endpoint_id if ep_obj else None,
                    "allowed_write_paths": write_paths,
                    "forbidden_paths": list(snapshot.plan.forbidden_paths),
                    "tools": node_spec.tools,
                    "max_turns": node_spec.max_turns,
                },
            )
            self.record_progress(
                task_id,
                node_id=stage.id,
                kind="stage_start",
                message=f"开始自主实施阶段 {stage.name}",
            )
            compiled = self.compiler.compile(
                snapshot,
                node_spec.id,
                task_prompt=effective_prompt,
                upstream_receipts=fresh_task.receipts,
                env_overrides=ep_env,
                temp_dir=effective_temp_dir,
            )
            out = await self.runner.run_node(compiled)
            self.record_progress(
                task_id,
                node_id=stage.id,
                kind="stage_end",
                message=(
                    f"自主实施阶段 {stage.name} 执行完成"
                    if out.ok
                    else f"自主实施阶段 {stage.name} 执行失败"
                ),
                turn=out.num_turns,
                detail=out.error or out.summary,
            )
            log_path = self.ledger.write_node_log(task_id, stage.id, out.raw_log)
            self.ledger.append_debug_event(
                task_id,
                "stage_end",
                node_id=stage.id,
                payload={
                    "ok": out.ok,
                    "model": node_spec.model,
                    "num_turns": out.num_turns,
                    "session_id": out.session_id,
                    "modified_files": out.modified_files,
                    "blocked_writes": out.blocked_writes,
                    "log_path": log_path,
                    "error": out.error,
                },
            )
            all_artifacts = list(dict.fromkeys([*scaffold_artifacts, *out.modified_files]))

            await self.ledger.append_receipt(
                task_id,
                Receipt(
                    node_id=stage.id,
                    status="ok" if out.ok else "failed",
                    summary=out.summary,
                    session_id=out.session_id,
                    artifacts=all_artifacts,
                    blocked_writes=out.blocked_writes,
                    log_path=log_path,
                ),
            )

            if not out.ok:
                return await self.ledger.update_task(
                    task_id,
                    status=TaskStatus.FAILED,
                    error_message=out.error or f"自主实施阶段 {stage.id} 执行失败",
                )

            full_impl_content = out.final_text or out.summary
            await self.ledger.save_stage_artifact(
                task_id,
                StageArtifact(
                    stage_id=stage.id,
                    title=stage.name,
                    summary=out.summary,
                    content_md=full_impl_content,
                    plan_ir=snapshot.plan.model_copy(deep=True),
                    frozen=True,
                ),
            )

            # 5. 如紧接着是 gate_verify 阶段且允许自动验收，立即推进执行硬闸门
            updated = await self.get_session(task_id)
            next_idx = updated.current_stage_index + 1
            if (
                auto_run_verify
                and next_idx < len(updated.stages)
                and updated.stages[next_idx].mode == StageMode.GATE_VERIFY
            ):
                await self.ledger.update_task(task_id, current_stage_index=next_idx)
                return await self._execute_gate_verify_stage(
                    task_id=task_id,
                    project=project,
                    stage=updated.stages[next_idx],
                    gates=gates,
                )

            if next_idx >= len(updated.stages):
                return await self.ledger.update_task(task_id, status=TaskStatus.DONE)

            return await self.ledger.update_task(task_id, status=TaskStatus.AWAITING_APPROVAL)

        # Git 项目：独立 git worktree 并行隔离（无需阻塞同项目其他会话）
        if project.is_git_repo:
            wt_path = task.worktree_path
            branch_name = task.branch_name
            if not wt_path:
                if task.branch_strategy == BranchStrategy.MERGE_INTO_EXISTING:
                    # 策略 A：基于目标既定分支创建临时隔离分支 worktree，避免分支冲突
                    wt_branch = f"autodeme/wt-{task_id}"
                    base_ref = task.target_branch or "HEAD"
                else:
                    wt_branch = (task.target_branch or "").strip() or f"autodeme/{task_id}"
                    base_ref = task.base_branch or "HEAD"
                try:
                    wt_info = await self.worktree_manager.create_worktree(
                        project.root_path,
                        task_id,
                        base_ref=base_ref,
                        branch_name=wt_branch,
                    )
                    wt_path = wt_info.worktree_path
                    branch_name = wt_info.branch_name
                except Exception as exc:
                    return await self.ledger.update_task(
                        task_id,
                        status=TaskStatus.BLOCKED,
                        error_message=f"创建 git worktree 失败: {exc}",
                    )
            return await _run_in_isolated_workspace(
                wt_path,
                worktree_path=wt_path,
                branch_name=branch_name,
            )

        # 非 Git 项目：按可写路径重叠分片锁（不重叠可并行）+ 写前本地备份
        async with self.path_lock_manager.acquire(project.root_path, task_id, write_paths):
            backup_path = self.backup_manager.backup_files(project.root_path, task_id, write_paths)
            return await _run_in_isolated_workspace(
                project.root_path,
                backup_dir=str(backup_path.resolve()),
            )

    async def _execute_gate_verify_stage(
        self,
        *,
        task_id: str,
        project: ProjectConfig,
        stage: StageDefinition,
        gates: list[GateFn] | None,
    ) -> TaskRecord:
        task = await self.get_session(task_id)
        await self.ledger.update_task(task_id, status=TaskStatus.VERIFYING)

        snapshot = task.snapshot or FrozenSnapshot(
            project_root=project.root_path,
            execution_cwd=task.worktree_path or project.root_path,
            plan=task.plan.model_copy(deep=True),
            acceptance_commands=merge_acceptance_commands(
                project.acceptance_commands,
                task.plan.acceptance_commands,
            ),
        )

        gate_results = await self._run_gates(
            snapshot,
            gates,
            task_id=task_id,
            acceptance_commands=snapshot.acceptance_commands,
        )

        # 若会话显式绑定了 E2E 目标，在验收阶段真正启动/探活并记录确定性闸门结果，结束即回收
        if task.e2e_target_id:
            target = next(
                (t for t in project.runtime_targets if t.id == task.e2e_target_id),
                None,
            )
            if target is not None:
                exec_cwd = Path(task.worktree_path or project.root_path)
                e2e_lease: RuntimeLease | None = None
                try:
                    e2e_lease = await self.runtime_manager.acquire(
                        task_id=task_id,
                        workspace_root=exec_cwd,
                        target=target,
                    )
                    self.register_active_e2e_lease(task_id, exec_cwd, e2e_lease)
                    gate_results.append(
                        GateCheckResult(
                            name=f"e2e_runtime:{target.id}",
                            passed=True,
                            summary=f"目标 {target.name} 启动与健康检查通过 ({e2e_lease.base_url})",
                        )
                    )
                except Exception as exc:
                    gate_results.append(
                        GateCheckResult(
                            name=f"e2e_runtime:{target.id}",
                            passed=False,
                            summary=f"E2E 运行目标启动/探活失败: {exc}",
                        )
                    )
                finally:
                    self.unregister_active_e2e_lease(task_id, exec_cwd)
                    if e2e_lease is not None:
                        await self.runtime_manager.release(e2e_lease.lease_id)

        # 公理 6 & 9：未配置任何确定性验收闸门时严禁静默标 DONE
        if not gate_results:
            empty_msg = (
                "未配置任何确定性验收闸门（acceptance_commands / gates / target_files / "
                "e2e_target 均为空），拒绝空跑放行"
            )
            await self.ledger.append_receipt(
                task_id,
                Receipt(
                    node_id=stage.id,
                    status="blocked",
                    summary=empty_msg,
                    unresolved=[empty_msg],
                ),
            )
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.BLOCKED,
                error_message=empty_msg,
            )

        failed_gates = [g for g in gate_results if not g.passed]
        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=stage.id,
                status="ok" if not failed_gates else "blocked",
                summary=(
                    f"确定性闸门全部通过（{len(gate_results)} 项）"
                    if not failed_gates
                    else f"确定性闸门未通过（{len(failed_gates)}/{len(gate_results)} 项失败）"
                ),
                gate_results=gate_results,
                unresolved=[f"{g.name}: {g.summary}" for g in failed_gates],
            ),
        )

        if failed_gates:
            err = "; ".join(f"{g.name}: {g.summary}" for g in failed_gates)
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.BLOCKED,
                error_message=f"出口闸门未通过: {err}",
            )

        await self.ledger.save_stage_artifact(
            task_id,
            StageArtifact(
                stage_id=stage.id,
                title=stage.name,
                summary=f"全部 {len(gate_results)} 项闸门验收通过",
                content_md="\n".join(f"- [PASS] {g.name}: {g.summary}" for g in gate_results),
                plan_ir=snapshot.plan.model_copy(deep=True),
                frozen=True,
            ),
        )

        updated = await self.get_session(task_id)
        next_idx = updated.current_stage_index + 1
        if next_idx < len(updated.stages):
            next_stage = updated.stages[next_idx]
            next_status = (
                TaskStatus.AWAITING_APPROVAL
                if next_stage.mode == StageMode.GIT_ACTION
                else TaskStatus.PLANNING
            )
            return await self.ledger.update_task(
                task_id,
                status=next_status,
                current_stage_index=next_idx,
                clear_error=True,
            )

        return await self.ledger.update_task(
            task_id,
            status=TaskStatus.DONE,
            clear_error=True,
        )

    def _build_acceptance_command_gates(
        self,
        *,
        task_id: str,
        commands: list[str],
    ) -> list[GateFn]:
        """将项目级验收命令编译为确定性硬闸门（退出码 0 通过，非 0 阻断并落盘输出摘要）。"""
        gate_fns: list[GateFn] = []
        for idx, raw_cmd in enumerate(commands, start=1):
            cmd = raw_cmd.strip()
            if not cmd:
                continue

            async def _run_cmd(
                snapshot: FrozenSnapshot,
                _cmd: str = cmd,
                _idx: int = idx,
            ) -> GateCheckResult:
                from autodeme.workspace.maven_isolation import (
                    build_maven_isolation_plan,
                    check_bash_maven_install_isolation,
                    detect_maven_version,
                )

                exec_cwd = Path(snapshot.execution_cwd or snapshot.project_root)
                effective_cmd = _cmd
                if "{CHANGED_MODULES}" in effective_cmd or "{CHANGED_FILES}" in effective_cmd:
                    f_match = re.search(r"-f\s+([^\s]+)/pom\.xml", effective_cmd)
                    mvn_rel = f_match.group(1) if f_match else None
                    changed_files, changed_mods = await resolve_changed_targets(
                        exec_cwd, maven_root_rel=mvn_rel
                    )
                    if "{CHANGED_MODULES}" in effective_cmd:
                        if not changed_mods:
                            return GateCheckResult(
                                name=f"acceptance_cmd_{_idx}",
                                passed=True,
                                summary=f"无改动子模块，跳过定向命令: {_cmd}",
                            )
                        effective_cmd = effective_cmd.replace(
                            "{CHANGED_MODULES}", ",".join(changed_mods)
                        )
                    if "{CHANGED_FILES}" in effective_cmd:
                        if not changed_files:
                            return GateCheckResult(
                                name=f"acceptance_cmd_{_idx}",
                                passed=True,
                                summary=f"无改动文件，跳过定向命令: {_cmd}",
                            )
                        effective_cmd = effective_cmd.replace(
                            "{CHANGED_FILES}", " ".join(changed_files)
                        )
                ok_mvn, _ = check_bash_maven_install_isolation(effective_cmd)
                if not ok_mvn:
                    sess_tmp = snapshot.temp_dir or str(self.temp_manager.ensure_temp_dir(task_id))
                    iso_plan = build_maven_isolation_plan(
                        session_temp_dir=sess_tmp,
                        project_root=snapshot.project_root,
                        maven_version=detect_maven_version(),
                    )
                    effective_cmd = f"{effective_cmd} {' '.join(iso_plan.jvm_args)}"
                rc, stdout, stderr = await run_command_in_process_group(
                    ["sh", "-c", effective_cmd],
                    cwd=exec_cwd,
                    timeout_s=180.0,
                )
                combined = "\n".join(
                    part.strip()
                    for part in (
                        f"$ {effective_cmd}",
                        f"template={_cmd}" if effective_cmd != _cmd else "",
                        f"exit_code={rc}",
                        f"--- stdout ---\n{stdout.strip()}" if stdout.strip() else "",
                        f"--- stderr ---\n{stderr.strip()}" if stderr.strip() else "",
                    )
                    if part
                )
                log_path = self.ledger.write_node_log(task_id, f"acceptance_cmd_{_idx}", combined)
                snippet = _extract_failure_snippet(stdout, stderr) if rc != 0 else ""
                if rc == 0:
                    summary = f"命令执行通过（exit=0）: {effective_cmd}"
                else:
                    summary = f"命令执行失败（exit={rc}）: {effective_cmd}"
                    if snippet:
                        summary += f" | {snippet}"
                self.ledger.append_debug_event(
                    task_id,
                    "gate_command_result",
                    node_id=f"acceptance_cmd_{_idx}",
                    payload={
                        "template_cmd": _cmd,
                        "effective_cmd": effective_cmd,
                        "exit_code": rc,
                        "passed": rc == 0,
                        "log_path": log_path,
                    },
                )
                return GateCheckResult(
                    name=f"acceptance_cmd_{_idx}",
                    passed=(rc == 0),
                    summary=summary,
                    details_log_path=log_path,
                )

            gate_fns.append(_run_cmd)
        return gate_fns

    async def _run_gates(
        self,
        snapshot: FrozenSnapshot,
        gates: list[GateFn] | None,
        *,
        task_id: str | None = None,
        acceptance_commands: list[str] | None = None,
    ) -> list[GateCheckResult]:
        """执行确定性硬闸门列表（未传自定义闸门时叠加项目验收命令与默认目标文件检查）。"""
        effective_gates: list[GateFn] = list(gates or [])
        has_cmd_gates = False
        if not effective_gates:
            if acceptance_commands and task_id:
                cmd_gates = self._build_acceptance_command_gates(
                    task_id=task_id,
                    commands=acceptance_commands,
                )
                has_cmd_gates = bool(cmd_gates)
                effective_gates.extend(cmd_gates)
            # 无真实命令闸门时，才把目标文件存在/非空作为默认硬闸门；
            # 有真实命令闸门时避免把重构搬迁/清空的旧文件误判为失败。
            if snapshot.plan.target_files and not has_cmd_gates:
                effective_gates.append(_default_target_files_gate)

        gate_results: list[GateCheckResult] = []
        for gate_fn in effective_gates:
            try:
                res = gate_fn(snapshot)
                gate_results.append(res if isinstance(res, GateCheckResult) else await res)
            except Exception as exc:
                gate_results.append(
                    GateCheckResult(
                        name=getattr(gate_fn, "__name__", "custom_gate"),
                        passed=False,
                        summary=f"闸门执行异常: {exc}",
                    )
                )
        return gate_results

    @staticmethod
    def _has_conflict_markers(file_path: Path) -> bool:
        """检查文件是否仍残留 Git 冲突标记。"""
        if not file_path.exists() or not file_path.is_file():
            return False
        text = file_path.read_text(encoding="utf-8", errors="replace")
        return any(
            line.startswith("<<<<<<<") or line.startswith(">>>>>>>") for line in text.splitlines()
        )

    async def _dispatch_git_committer_conflict_resolver(
        self,
        *,
        project: ProjectConfig,
        task: TaskRecord,
        wt_root: Path,
        conflicts: list[str],
        rebase_output: str,
    ) -> tuple[bool, str]:
        """派发专职 git-committer 代理（全新独立 Session，仅允许读写冲突文件）解决冲突。"""
        agent_asset = get_preset_agent("git-committer")
        conflict_node = NodeSpec(
            id="git_committer_conflict",
            role="Git 冲突解决代理",
            agent_asset_id=agent_asset.id,
            model=agent_asset.model or "auto",
            tools=["Read", "Edit"],
            allowed_tools=["Read"],
            disallowed_tools=["Write", "MultiEdit", "Bash", "Glob", "Grep"],
            permission_mode="default",
            allowed_read_paths=list(conflicts),
            allowed_write_paths=list(conflicts),
            max_turns=6,
        )
        temp_dir = task.temp_dir or str(self.temp_manager.ensure_temp_dir(task.task_id))
        snap = FrozenSnapshot(
            revision=task.current_revision,
            reason="patch",
            project_root=project.root_path,
            execution_cwd=str(wt_root),
            temp_dir=temp_dir,
            plan=task.plan.model_copy(deep=True),
            acceptance_commands=merge_acceptance_commands(
                project.acceptance_commands,
                task.plan.acceptance_commands,
            ),
            assets={agent_asset.id: agent_asset},
            nodes={conflict_node.id: conflict_node},
        )
        prompt = (
            "当前 git rebase 发生冲突，请仅读取并编辑以下冲突文件以安全解决冲突标记：\n"
            f"冲突文件：{conflicts}\n"
            f"目标需求摘要：{task.plan.summary or task.plan.requirement}\n"
            f"rebase 输出摘要：\n{rebase_output[:1000]}"
        )
        compiled = self.compiler.compile(
            snap,
            conflict_node.id,
            task_prompt=prompt,
            upstream_receipts=task.receipts[-3:],
            env_overrides=project.env_overrides,
            temp_dir=temp_dir,
        )
        out = await self.runner.run_node(compiled)
        log_path = self.ledger.write_node_log(task.task_id, "git_committer_conflict", out.raw_log)
        await self.ledger.append_receipt(
            task.task_id,
            Receipt(
                node_id="git_committer_conflict",
                revision=task.current_revision,
                kind="git",
                status="ok" if out.ok else "blocked",
                summary=out.summary or (out.error or "冲突解决代理执行失败"),
                session_id=out.session_id,
                artifacts=list(conflicts),
                blocked_writes=out.blocked_writes,
                unresolved=[] if out.ok else [out.error or "冲突解决代理未完成"],
                log_path=log_path,
            ),
        )
        if not out.ok:
            return False, out.error or "git-committer 代理执行失败"

        # 校验冲突文件中是否仍残留冲突标记
        still_conflicted = [
            rel for rel in conflicts if self._has_conflict_markers(ensure_within_root(wt_root, rel))
        ]
        if still_conflicted:
            return False, f"冲突标记未彻底清除: {still_conflicted}"

        # 暂存已解决的冲突文件并继续 rebase
        rc_add, _, err_add = await self.worktree_manager._run_git(wt_root, "add", "--", *conflicts)
        if rc_add != 0:
            return False, f"暂存已解决冲突文件失败: {err_add.strip()}"

        cont = await self.worktree_manager.continue_rebase(wt_root)
        if not cont.ok:
            if cont.conflicts:
                return False, f"continue rebase 后仍有冲突: {cont.conflicts}"
            return False, f"continue rebase 失败: {cont.output}"
        return True, "冲突已由 git-committer 解决并完成 rebase"

    async def authorize_git_commit(
        self,
        task_id: str,
        commit_message: str,
        *,
        files: list[str] | None = None,
        push: bool = False,
        remote: str = "origin",
        max_retries: int = 3,
        gates: list[GateFn] | None = None,
    ) -> TaskRecord:
        """人工显式授权 Git 提交与受控交付闭环（全程持有 Per-Repo Merge Lock，严禁 --force）。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        if not project.is_git_repo:
            raise RuntimeError("非 Git 项目不支持 authorize_git_commit")
        if not task.worktree_path:
            raise RuntimeError(f"会话 {task_id} 未绑定独立的 git worktree")

        wt_root = Path(task.worktree_path).resolve(strict=True)
        merge_lock = self._get_repo_merge_lock(project.root_path)

        async with merge_lock:
            task = await self.get_session(task_id)
            if task.plan.target_files:
                declared_whitelist = {
                    ensure_within_root(wt_root, p).relative_to(wt_root).as_posix()
                    for p in task.plan.target_files
                }
                requested_files = list(files) if files is not None else list(task.plan.target_files)
                if not requested_files:
                    raise RuntimeError("没有声明可提交的目标文件")
                for f in requested_files:
                    rel = ensure_within_root(wt_root, f).relative_to(wt_root).as_posix()
                    if rel not in declared_whitelist:
                        raise RuntimeError(f"文件 {rel} 不在任务声明白名单内，拒绝提交")
            else:
                changed_in_wt = await self.worktree_manager.list_changed_files(wt_root)
                requested_files = list(files) if files is not None else changed_in_wt
                if not requested_files:
                    raise RuntimeError("工作树中没有可提交的变更文件")
                for f in requested_files:
                    rel = ensure_within_root(wt_root, f).relative_to(wt_root).as_posix()
                    if rel not in set(changed_in_wt):
                        raise RuntimeError(f"文件 {rel} 不在当前 worktree 变更列表中，拒绝提交")

            # 1. 预暂存声明文件并执行 Commit 前物理安全闸门
            await self.worktree_manager._run_git(wt_root, "reset")
            rc_add, _, err_add = await self.worktree_manager._run_git(
                wt_root, "add", "--", *requested_files
            )
            if rc_add != 0:
                raise RuntimeError(f"暂存声明文件失败: {err_add.strip()}")

            safety = await check_staged_commit_safety(wt_root)
            if not safety.passed:
                await self.worktree_manager._run_git(wt_root, "reset")
                await self.ledger.append_receipt(
                    task_id,
                    Receipt(
                        node_id="git_safety_gate",
                        revision=task.current_revision,
                        kind="git",
                        status="blocked",
                        summary=safety.summary,
                        artifacts=requested_files,
                        unresolved=[
                            *safety.blocked_paths,
                            *safety.secret_findings,
                            *([safety.oversized_reason] if safety.oversized_reason else []),
                        ],
                    ),
                )
                return await self.ledger.update_task(
                    task_id,
                    status=TaskStatus.WAITING_INPUT,
                    error_message=safety.summary,
                )

            # 2. 执行本地声明文件 commit
            commit_sha = await self.worktree_manager.commit_declared_files(
                task.worktree_path,
                requested_files,
                commit_message,
            )
            await self.ledger.append_receipt(
                task_id,
                Receipt(
                    node_id="git_commit",
                    revision=task.current_revision,
                    kind="git",
                    status="ok",
                    summary=f"人工授权提交成功: {commit_sha} ({commit_message})",
                    artifacts=requested_files,
                ),
            )

            # 3. 配置了 remote 且需 push 或同步远端分支时，执行 fetch → rebase → gates → push
            has_remote = await self.worktree_manager.has_remote(wt_root, remote)
            target_sync_branch = (
                task.target_branch
                if task.branch_strategy == BranchStrategy.MERGE_INTO_EXISTING and task.target_branch
                else (task.base_branch or task.branch_name)
            )
            should_sync_remote = has_remote and (push or bool(target_sync_branch))
            # 当未显式 push 时，仅在远端确实存在该分支时执行 rebase 同步
            if has_remote and not push and target_sync_branch:
                fetched_ok, _ = await self.worktree_manager.fetch_remote_branch(
                    wt_root, remote, target_sync_branch
                )
                should_sync_remote = fetched_ok

            if should_sync_remote and target_sync_branch:
                rebased_ever = False
                rebase_attempts = task.rebase_attempts
                pushed_ok = False
                last_error = ""

                for attempt in range(1, max(1, max_retries) + 1):
                    rebase_attempts += 1
                    await self.ledger.update_task(task_id, rebase_attempts=rebase_attempts)

                    fetch_ok, fetch_out = await self.worktree_manager.fetch_remote_branch(
                        wt_root, remote, target_sync_branch
                    )
                    if not fetch_ok:
                        if push:
                            last_error = f"fetch {remote}/{target_sync_branch} 失败: {fetch_out}"
                            continue
                        break

                    remote_ref = f"{remote}/{target_sync_branch}"
                    # 记录 rebase 前 HEAD，用于判断是否实际发生了历史重放
                    _, before_head, _ = await self.worktree_manager._run_git(
                        wt_root, "rev-parse", "HEAD"
                    )
                    rebase_res = await self.worktree_manager.rebase_onto(wt_root, remote_ref)
                    if not rebase_res.ok:
                        conflicts = (
                            rebase_res.conflicts
                            or await self.worktree_manager.list_conflict_files(wt_root)
                        )
                        if not conflicts:
                            await self.worktree_manager.abort_rebase(wt_root)
                            last_error = f"rebase 到 {remote_ref} 失败: {rebase_res.output}"
                            await self.ledger.append_receipt(
                                task_id,
                                Receipt(
                                    node_id="git_rebase",
                                    revision=task.current_revision,
                                    kind="git",
                                    status="blocked",
                                    summary=last_error,
                                    unresolved=[last_error],
                                ),
                            )
                            return await self.ledger.update_task(
                                task_id,
                                status=TaskStatus.WAITING_INPUT,
                                error_message=last_error,
                            )

                        # 派发 git-committer 代理尝试解决冲突
                        (
                            resolved_ok,
                            resolved_msg,
                        ) = await self._dispatch_git_committer_conflict_resolver(
                            project=project,
                            task=await self.get_session(task_id),
                            wt_root=wt_root,
                            conflicts=conflicts,
                            rebase_output=rebase_res.output,
                        )
                        if not resolved_ok:
                            await self.worktree_manager.abort_rebase(wt_root)
                            last_error = f"rebase 冲突未能自动解决（已 abort）: {resolved_msg}"
                            return await self.ledger.update_task(
                                task_id,
                                status=TaskStatus.WAITING_INPUT,
                                error_message=last_error,
                            )
                        rebased_ever = True
                    else:
                        _, after_head, _ = await self.worktree_manager._run_git(
                            wt_root, "rev-parse", "HEAD"
                        )
                        if (
                            before_head.strip() != after_head.strip()
                            or "successfully rebased" in rebase_res.output.lower()
                        ):
                            rebased_ever = True

                    # 只要发生过 rebase（无论有无冲突），强制重跑验收闸门
                    if rebased_ever:
                        fresh_task = await self.get_session(task_id)
                        snap = (
                            fresh_task.snapshot.model_copy(update={"execution_cwd": str(wt_root)})
                            if fresh_task.snapshot is not None
                            else FrozenSnapshot(
                                revision=fresh_task.current_revision,
                                project_root=project.root_path,
                                execution_cwd=str(wt_root),
                                plan=fresh_task.plan.model_copy(deep=True),
                                acceptance_commands=merge_acceptance_commands(
                                    project.acceptance_commands,
                                    fresh_task.plan.acceptance_commands,
                                ),
                            )
                        )
                        gate_results = await self._run_gates(
                            snap,
                            gates,
                            task_id=task_id,
                            acceptance_commands=snap.acceptance_commands,
                        )
                        failed_gates = [g for g in gate_results if not g.passed]
                        await self.ledger.append_receipt(
                            task_id,
                            Receipt(
                                node_id="git_rebase_verify",
                                revision=fresh_task.current_revision,
                                kind="gate",
                                status="ok" if not failed_gates else "blocked",
                                summary=(
                                    f"Rebase 后重跑闸门全部通过（{len(gate_results)} 项）"
                                    if not failed_gates
                                    else (
                                        f"Rebase 后重跑闸门失败"
                                        f"（{len(failed_gates)}/{len(gate_results)} 项）"
                                    )
                                ),
                                gate_results=gate_results,
                                unresolved=[f"{g.name}: {g.summary}" for g in failed_gates],
                            ),
                        )
                        if failed_gates:
                            err = "; ".join(f"{g.name}: {g.summary}" for g in failed_gates)
                            return await self.ledger.update_task(
                                task_id,
                                status=TaskStatus.WAITING_INPUT,
                                error_message=f"Rebase 后验收闸门未通过: {err}",
                            )

                    # 若不要求 push，同步+重验完成后直接退出循环
                    if not push:
                        pushed_ok = True
                        break

                    # 推送分支（严禁 --force）；若为 MERGE_INTO_EXISTING，推送目标 refspec
                    push_ref = (
                        f"HEAD:{target_sync_branch}"
                        if task.branch_strategy == BranchStrategy.MERGE_INTO_EXISTING
                        else (task.branch_name or f"HEAD:{target_sync_branch}")
                    )
                    p_ok, p_out, is_nff = await self.worktree_manager.push_branch(
                        wt_root, push_ref, remote=remote
                    )
                    if p_ok:
                        await self.ledger.append_receipt(
                            task_id,
                            Receipt(
                                node_id="git_push",
                                revision=task.current_revision,
                                kind="git",
                                status="ok",
                                summary=f"已安全推送至 {remote} ({push_ref})，第 {attempt} 次尝试",
                                artifacts=[push_ref],
                            ),
                        )
                        pushed_ok = True
                        break

                    last_error = f"推送失败（第 {attempt}/{max_retries} 次）: {p_out}"
                    await self.ledger.append_receipt(
                        task_id,
                        Receipt(
                            node_id="git_push",
                            revision=task.current_revision,
                            kind="git",
                            status="blocked",
                            summary=last_error,
                            unresolved=[last_error],
                        ),
                    )
                    if not is_nff:
                        return await self.ledger.update_task(
                            task_id,
                            status=TaskStatus.WAITING_INPUT,
                            error_message=last_error,
                        )

                if push and not pushed_ok:
                    return await self.ledger.update_task(
                        task_id,
                        status=TaskStatus.WAITING_INPUT,
                        error_message=last_error or f"推送重试达上限（{max_retries} 次）",
                    )

            # 4. 策略 A：提交（及同步）后安全合入本地目标既定分支
            if (
                task.branch_strategy == BranchStrategy.MERGE_INTO_EXISTING
                and task.target_branch
                and task.branch_name
            ):
                merge_res = await self.worktree_manager.merge_branch_into_target(
                    project.root_path,
                    task.branch_name,
                    task.target_branch,
                )
                await self.ledger.append_receipt(
                    task_id,
                    Receipt(
                        node_id="git_merge",
                        revision=task.current_revision,
                        kind="git",
                        status="ok" if merge_res.ok else "blocked",
                        summary=merge_res.message,
                        artifacts=[task.target_branch] if merge_res.ok else [],
                        unresolved=[] if merge_res.ok else [merge_res.message],
                    ),
                )
                if not merge_res.ok:
                    return await self.ledger.update_task(
                        task_id,
                        status=TaskStatus.WAITING_INPUT,
                        error_message=merge_res.message,
                    )

            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.DONE,
                clear_error=True,
            )

    # ------------------------------------------------------------------
    # 会话控制：暂停 / 取消 / 恢复 / 原地小修 / 回退上游重做
    # ------------------------------------------------------------------

    async def pause_session(
        self,
        task_id: str,
        reason: str = "用户手动暂停",
    ) -> TaskRecord:
        """暂停会话：取消在途异步句柄，保留 worktree 与已写代码不动，记录 pause 回执。"""
        task = await self.get_session(task_id)
        await self._cancel_running_handle(task_id)
        cur_stage_id = task.current_stage.id if task.current_stage else "system"
        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=cur_stage_id,
                revision=task.current_revision,
                kind="pause",
                status="blocked",
                summary=reason,
            ),
        )
        return await self.ledger.update_task(
            task_id,
            status=TaskStatus.PAUSED,
            error_message=reason,
        )

    async def cancel_session(
        self,
        task_id: str,
        *,
        reason: str = "用户终止会话",
        cleanup_worktree: bool = False,
    ) -> TaskRecord:
        """取消会话：取消在途任务，记录 cancel 回执；仅在显式请求时拆除 worktree。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id) if task.project_id else None
        await self._cancel_running_handle(task_id)

        if cleanup_worktree and task.worktree_path and project and project.is_git_repo:
            await self.lsp_manager.shutdown_workspace(task.worktree_path)
            await self.worktree_manager.remove_worktree(
                project.root_path,
                task.worktree_path,
                branch_name=task.branch_name,
            )

        cur_stage_id = task.current_stage.id if task.current_stage else "system"
        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=cur_stage_id,
                revision=task.current_revision,
                kind="cancel",
                status="blocked",
                summary=reason,
            ),
        )
        return await self.ledger.update_task(
            task_id,
            status=TaskStatus.CANCELLED,
            error_message=reason,
        )

    async def resume_session(self, task_id: str) -> TaskRecord:
        """从 PAUSED 恢复到当前阶段可继续态（绝不续接旧 transcript）。"""
        task = await self.get_session(task_id)
        if task.status != TaskStatus.PAUSED:
            raise RuntimeError(
                f"会话 {task_id} 当前状态为 {task.status.value}，仅 PAUSED 状态可恢复"
            )
        cur_stage = task.current_stage
        if cur_stage is None:
            next_status = TaskStatus.AWAITING_APPROVAL
        elif cur_stage.mode == StageMode.INTERACTIVE_READONLY:
            next_status = TaskStatus.PLANNING
        elif cur_stage.mode == StageMode.AUTONOMOUS_WRITE:
            next_status = (
                TaskStatus.FROZEN if task.snapshot is not None else TaskStatus.AWAITING_APPROVAL
            )
        else:
            next_status = TaskStatus.AWAITING_APPROVAL

        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=cur_stage.id if cur_stage else "system",
                revision=task.current_revision,
                kind="stage",
                status="ok",
                summary=f"会话已从暂停恢复至 {next_status.value}（将在新 Session 中继续）",
            ),
        )
        return await self.ledger.update_task(
            task_id,
            status=next_status,
            clear_error=True,
        )

    async def apply_patch_turn(
        self,
        task_id: str,
        instruction: str,
        *,
        gates: list[GateFn] | None = None,
        max_turns: int = 48,
    ) -> TaskRecord:
        """原地小修微调：不退回上游、不改阶段索引、启动全新独立 Session 实施补丁并可选重跑闸门。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        self._cache_project_lsp_config(project)
        execution_cwd = task.worktree_path or project.root_path
        write_paths = list(task.plan.target_files) if task.plan.target_files else ["."]

        new_patch_count = task.patch_count + 1
        # 非 Git 项目创建增量备份 patch-<m>
        if not project.is_git_repo:
            self.backup_manager.backup_files(
                project.root_path,
                f"{task_id}-patch-{new_patch_count}",
                write_paths,
            )

        agent_asset = get_preset_agent("implementer")
        patch_node = NodeSpec(
            id=f"patch_{new_patch_count}",
            role="原地小修代理",
            agent_asset_id=agent_asset.id,
            model=agent_asset.model or "auto",
            tools=list(agent_asset.tools),
            allowed_tools=list(agent_asset.allowed_tools),
            disallowed_tools=list(agent_asset.disallowed_tools),
            permission_mode=agent_asset.permission_mode or "default",
            allowed_write_paths=write_paths,
            max_turns=max_turns,
        )
        temp_dir = task.temp_dir or str(self.temp_manager.ensure_temp_dir(task_id))
        base_assets = dict(task.snapshot.assets) if task.snapshot else {}
        base_assets[agent_asset.id] = agent_asset
        db_profile_id, db_access_mode, db_tools = self._resolve_stage_db_binding(project, task)
        mounted_refs = self._resolve_mounted_reference_repos(project, task)
        self._cache_reference_repos(execution_cwd, project, mounted_refs)
        patch_snapshot = FrozenSnapshot(
            revision=task.current_revision,
            parent_revision=task.snapshot.revision if task.snapshot else None,
            reason="patch",
            project_root=project.root_path,
            execution_cwd=execution_cwd,
            snapshot_assets_dir=task.snapshot.snapshot_assets_dir if task.snapshot else None,
            temp_dir=temp_dir,
            git_head=task.snapshot.git_head if task.snapshot else None,
            plan=task.plan.model_copy(deep=True),
            acceptance_commands=merge_acceptance_commands(
                project.acceptance_commands,
                task.plan.acceptance_commands,
                task.snapshot.acceptance_commands if task.snapshot else [],
            ),
            assets=base_assets,
            nodes={patch_node.id: patch_node},
            lsp_enabled=project.lsp.enabled,
            lsp_tools=list(LSP_MCP_TOOL_NAMES) if project.lsp.enabled else [],
            reference_repos=mounted_refs,
            db_profile_id=db_profile_id,
            db_access_mode=db_access_mode,
            db_tools=db_tools,
        )

        # 组装最小必要上下文：冻结 PlanIR 摘要 + 当前改动摘要 + 上次失败闸门摘要 + 本轮 instruction
        diff_text = await self.get_session_diff(task_id)
        last_failed_gate_summary = ""
        for rec in reversed(task.receipts):
            failed_gs = [g for g in rec.gate_results if not g.passed]
            if failed_gs:
                last_failed_gate_summary = "; ".join(f"{g.name}: {g.summary}" for g in failed_gs)
                break

        prompt_parts = [
            (
                f"冻结方案摘要（rev-{task.current_revision}）："
                f"{task.plan.summary or task.plan.requirement}"
            ),
            f"目标文件范围：{write_paths}",
        ]
        if diff_text.strip():
            prompt_parts.append(f"当前工作区改动摘要：\n{diff_text[:2000]}")
        if last_failed_gate_summary:
            prompt_parts.append(f"上次失败闸门摘要：\n{last_failed_gate_summary}")
        prompt_parts.append(f"本轮原地小修指令：\n{instruction}")

        ep_env, _ep = await self.resolve_effective_endpoint_env(project, task)
        compiled = self.compiler.compile(
            patch_snapshot,
            patch_node.id,
            task_prompt="\n\n".join(prompt_parts),
            upstream_receipts=task.receipts[-3:],
            env_overrides=ep_env,
            temp_dir=temp_dir,
        )
        out = await self.runner.run_node(compiled)
        log_path = self.ledger.write_node_log(task_id, patch_node.id, out.raw_log)

        if not out.ok:
            await self.ledger.append_receipt(
                task_id,
                Receipt(
                    node_id=patch_node.id,
                    revision=task.current_revision,
                    kind="patch",
                    status="failed",
                    summary=out.summary or (out.error or "原地小修失败"),
                    session_id=out.session_id,
                    blocked_writes=out.blocked_writes,
                    log_path=log_path,
                ),
            )
            stuck_msg = self._stuck_detector.record_error(
                task_id, patch_node.id, out.error or out.summary
            )
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.WAITING_INPUT if stuck_msg else TaskStatus.BLOCKED,
                patch_count=new_patch_count,
                error_message=stuck_msg or out.error or "原地小修执行失败",
            )

        # 若传入了 gates，自动重跑确定性验收闸门
        gate_results: list[GateCheckResult] = []
        if gates is not None:
            gate_results = await self._run_gates(
                patch_snapshot,
                gates,
                task_id=task_id,
                acceptance_commands=project.acceptance_commands,
            )

        failed_gates = [g for g in gate_results if not g.passed]
        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=patch_node.id,
                revision=task.current_revision,
                kind="patch",
                status="ok" if not failed_gates else "blocked",
                summary=out.summary or f"完成第 {new_patch_count} 次原地小修",
                session_id=out.session_id,
                artifacts=list(out.modified_files),
                blocked_writes=out.blocked_writes,
                gate_results=gate_results,
                unresolved=[f"{g.name}: {g.summary}" for g in failed_gates],
                log_path=log_path,
            ),
        )

        if failed_gates:
            err = "; ".join(f"{g.name}: {g.summary}" for g in failed_gates)
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.BLOCKED,
                patch_count=new_patch_count,
                error_message=f"原地小修后闸门未通过: {err}",
            )

        next_status = TaskStatus.AWAITING_APPROVAL if gates is not None else task.status
        return await self.ledger.update_task(
            task_id,
            status=next_status,
            patch_count=new_patch_count,
            clear_error=True,
        )

    async def repair_failed_verify(
        self,
        task_id: str,
        *,
        max_auto_retries: int = 2,
        gates: list[GateFn] | None = None,
    ) -> TaskRecord:
        """验收阻断一键原地自修复：按失败闸门摘要最小修复并重跑验收，严禁无限重试。"""
        task = await self.get_session(task_id)
        if task.status != TaskStatus.BLOCKED:
            raise RuntimeError(
                f"当前会话状态为 {task.status.value}，仅 blocked 状态的验收阶段支持一键自修复"
            )

        if task.patch_count >= max_auto_retries:
            limit_msg = (
                f"已达到自动自修复重试上限（{max_auto_retries} 次），"
                "请人工介入排查或回退上游调整方案。"
            )
            self.ledger.append_debug_event(
                task_id,
                "verify_repair_limit",
                node_id=task.current_stage.id if task.current_stage else "verify",
                payload={
                    "patch_count": task.patch_count,
                    "max_auto_retries": max_auto_retries,
                },
            )
            return await self.ledger.update_task(
                task_id,
                status=TaskStatus.BLOCKED,
                error_message=limit_msg,
            )

        failed_summaries: list[str] = []
        # 优先从最近一次 verify / gate_verify 回执收集失败闸门
        for rec in reversed(task.receipts):
            if rec.node_id == "verify" or rec.status == "blocked":
                failed_gs = [g for g in rec.gate_results if not g.passed]
                if failed_gs:
                    failed_summaries = [f"{g.name}: {g.summary}" for g in failed_gs]
                    break
        if not failed_summaries and task.error_message:
            failed_summaries = [task.error_message]

        failure_block = "\n".join(f"- {item}" for item in failed_summaries) or "- 未知验收失败"
        target_files = list(task.plan.target_files) if task.plan.target_files else ["."]
        forbidden_paths = list(task.plan.forbidden_paths)
        repair_prompt = (
            "验收闸门未通过，请针对以下失败项做最小化修复，并严格遵守文件边界：\n"
            f"{failure_block}\n\n"
            f"允许修改的目标文件范围：{target_files}\n"
            f"禁止触碰路径：{forbidden_paths}\n"
            "仅修复上述失败原因，不要扩大改动范围或改动无关代码。"
        )

        attempt = task.patch_count + 1
        effective_gates = gates if gates is not None else []
        self.record_progress(
            task_id,
            node_id="verify",
            kind="verify_repair_start",
            message=f"启动第 {attempt} 次验收自修复",
            turn=attempt,
        )
        repaired = await self.apply_patch_turn(
            task_id,
            repair_prompt,
            gates=effective_gates,
            max_turns=48,
        )

        if repaired.status == TaskStatus.AWAITING_APPROVAL:
            next_idx = repaired.current_stage_index + 1
            if next_idx < len(repaired.stages):
                next_stage = repaired.stages[next_idx]
                next_status = (
                    TaskStatus.AWAITING_APPROVAL
                    if next_stage.mode == StageMode.GIT_ACTION
                    else TaskStatus.PLANNING
                )
                repaired = await self.ledger.update_task(
                    task_id,
                    status=next_status,
                    current_stage_index=next_idx,
                    clear_error=True,
                )
            else:
                repaired = await self.ledger.update_task(
                    task_id,
                    status=TaskStatus.DONE,
                    clear_error=True,
                )

        self.ledger.append_debug_event(
            task_id,
            "verify_repair",
            node_id="verify",
            payload={
                "attempt": attempt,
                "max_auto_retries": max_auto_retries,
                "status": repaired.status.value,
                "failed_summaries": failed_summaries,
            },
        )
        self.record_progress(
            task_id,
            node_id="verify",
            kind="verify_repair_end",
            message=f"第 {attempt} 次验收自修复结束（状态：{repaired.status.value}）",
            turn=attempt,
        )
        return repaired

    async def rewind_to_stage(
        self,
        task_id: str,
        target_stage_id: str,
        *,
        reason: str = "",
        worktree_policy: str = "keep_changes",
    ) -> TaskRecord:
        """回退上游重做：归档旧快照与旧产物、升级 revision、标记下游 stale 并按策略处理工作区。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        await self._cancel_running_handle(task_id)

        target_idx = next(
            (i for i, st in enumerate(task.stages) if st.id == target_stage_id),
            None,
        )
        if target_idx is None:
            raise KeyError(f"会话 {task_id} 中不存在目标阶段: {target_stage_id}")

        old_rev = task.current_revision
        new_rev = old_rev + 1

        # 1. 深拷贝归档当前快照进 snapshot_history（绝不修改旧快照目录）
        new_snapshot_history = list(task.snapshot_history)
        if task.snapshot is not None:
            new_snapshot_history.append(task.snapshot.model_copy(deep=True))

        # 2. 目标阶段及之后产物以 archived 归档进 artifact_history；
        #    目标阶段设为 draft/frozen=False，下游标 stale/frozen=False，上游保留 frozen=True
        new_artifact_history = list(task.artifact_history)
        for idx in range(target_idx, len(task.stages)):
            st = task.stages[idx]
            art = task.artifacts.get(st.id)
            if art is None:
                continue
            archived_copy = art.model_copy(
                deep=True,
                update={"status": "archived", "frozen": False},
            )
            new_artifact_history.append(archived_copy)
            updated_status = "draft" if idx == target_idx else "stale"
            updated_art = art.model_copy(
                update={
                    "status": updated_status,
                    "frozen": False,
                    "revision": new_rev if idx == target_idx else art.revision,
                }
            )
            await self.ledger.save_stage_artifact(task_id, updated_art)

        # 3. 工作区策略处理
        archive_ref: str | None = None
        if worktree_policy == "reset_to_base":
            if project.is_git_repo and task.worktree_path:
                archive_ref = await self.worktree_manager.create_archive_ref(
                    project.root_path,
                    task_id,
                    old_rev,
                    task.worktree_path,
                )
                base_ref = (
                    (task.snapshot.git_head if task.snapshot else None)
                    or task.base_branch
                    or "HEAD"
                )
                await self.worktree_manager.reset_worktree_to_base(task.worktree_path, base_ref)
                await self.lsp_manager.invalidate_workspace(task.worktree_path)
            elif not project.is_git_repo and task.backup_dir:
                self.backup_manager.rollback(project.root_path, task.backup_dir)
                await self.lsp_manager.invalidate_workspace(project.root_path)

        # 4. 升级 plan.version 与 current_revision，记录 rewind 回执
        new_plan = task.plan.model_copy(update={"version": task.plan.version + 1})
        target_stage = task.stages[target_idx]
        next_status = (
            TaskStatus.PLANNING
            if target_stage.mode == StageMode.INTERACTIVE_READONLY
            else TaskStatus.AWAITING_APPROVAL
        )
        summary_parts = [
            (
                f"已回退至阶段 {target_stage.name}({target_stage_id})，"
                f"修订版 rev-{old_rev} → rev-{new_rev}"
            ),
            f"工作区策略: {worktree_policy}",
        ]
        if archive_ref:
            summary_parts.append(f"归档引用: {archive_ref}")
        if reason:
            summary_parts.append(f"原因: {reason}")

        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id=target_stage_id,
                revision=new_rev,
                kind="rewind",
                status="ok",
                summary="；".join(summary_parts),
                artifacts=[archive_ref] if archive_ref else [],
            ),
        )
        return await self.ledger.update_task(
            task_id,
            status=next_status,
            plan=new_plan,
            current_revision=new_rev,
            current_stage_index=target_idx,
            snapshot_history=new_snapshot_history,
            artifact_history=new_artifact_history,
            clear_error=True,
        )

    async def reset_and_rerun_stage(
        self,
        task_id: str,
        stage_id: str,
        *,
        reason: str = "重置本阶段并重跑",
        worktree_policy: str | None = None,
    ) -> TaskRecord:
        """统一支持 4 个阶段各自「重置本阶段基点并重跑」：归档旧尝试、保留上游冻结产物。"""
        task = await self.get_session(task_id)
        target_stage = next((st for st in task.stages if st.id == stage_id), None)
        if target_stage is None:
            raise KeyError(f"会话 {task_id} 中不存在目标阶段: {stage_id}")

        # 写阶段默认重置工作区到基点（自动创建隐藏归档 ref）；只读/验收阶段默认保留代码改动
        effective_policy = worktree_policy
        if effective_policy is None:
            effective_policy = (
                "reset_to_base"
                if target_stage.mode == StageMode.AUTONOMOUS_WRITE
                else "keep_changes"
            )

        updated = await self.rewind_to_stage(
            task_id,
            stage_id,
            reason=reason,
            worktree_policy=effective_policy,
        )
        # 清空本阶段旧产物正文，确保重跑从干净本阶段起点开始（历史已在 artifact_history 留档）
        existing_art = updated.artifacts.get(stage_id)
        if existing_art is not None:
            await self.ledger.save_stage_artifact(
                task_id,
                existing_art.model_copy(
                    update={
                        "summary": "",
                        "content_md": "",
                        "status": "draft",
                        "frozen": False,
                    }
                ),
            )
        return await self.get_session(task_id)

    async def rollback_non_git_session(self, task_id: str) -> list[str]:
        """非 Git 项目一键从备份目录回滚改动并删除新建文件。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        if project.is_git_repo:
            raise RuntimeError("Git 项目请使用 worktree 清理，无需调用 rollback_non_git_session")
        if not task.backup_dir:
            raise RuntimeError(f"会话 {task_id} 不存在本地备份目录")

        restored = self.backup_manager.rollback(project.root_path, task.backup_dir)
        await self.ledger.append_receipt(
            task_id,
            Receipt(
                node_id="rollback",
                status="ok",
                summary=f"已从本地备份回滚 {len(restored)} 个文件",
                artifacts=restored,
            ),
        )
        return restored

    async def get_session_diff(self, task_id: str) -> str:
        """获取会话当前改动 Diff（Git 走 worktree diff，非 Git 走备份 difflib diff）。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        if project.is_git_repo and task.worktree_path:
            return await self.worktree_manager.get_worktree_diff(task.worktree_path)
        if task.backup_dir:
            return self.backup_manager.generate_backup_diff(project.root_path, task.backup_dir)
        return ""

    async def get_workspace_file_diffs(
        self,
        task_id: str,
        *,
        max_diff_chars: int = 12000,
    ) -> list[dict[str, Any]]:
        """按文件返回工作区改动状态与 Diff 预览（跳过敏感文件，Git/非 Git 安全兼容）。"""
        task = await self.get_session(task_id)
        project = await self.get_project(task.project_id)
        exec_cwd = Path(task.worktree_path or project.root_path)
        if not project.is_git_repo or not exec_cwd.exists():
            return []

        rc, out, _ = await run_command_in_process_group(
            ["git", "-C", str(exec_cwd), "status", "--porcelain"],
            cwd=exec_cwd,
            timeout_s=15.0,
        )
        if rc != 0 or not out.strip():
            return []

        results: list[dict[str, Any]] = []
        for raw_line in out.splitlines():
            if len(raw_line) < 4:
                continue
            status_code = raw_line[:2].strip() or "M"
            rel_path = raw_line[3:].strip()
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1].strip()
            if rel_path.startswith('"') and rel_path.endswith('"'):
                rel_path = rel_path[1:-1]
            if not rel_path or _is_sensitive_diff_path(rel_path):
                continue

            diff_text = ""
            truncated = False
            if status_code == "??":
                file_path = exec_cwd / rel_path
                if file_path.is_file():
                    try:
                        content = file_path.read_text(encoding="utf-8", errors="replace")
                        prefixed = "\n".join(f"+ {ln}" for ln in content.splitlines())
                        if len(prefixed) > max_diff_chars:
                            diff_text = prefixed[:max_diff_chars]
                            truncated = True
                        else:
                            diff_text = prefixed
                    except OSError:
                        diff_text = ""
            else:
                d_rc, d_out, _ = await run_command_in_process_group(
                    ["git", "-C", str(exec_cwd), "diff", "--", rel_path],
                    cwd=exec_cwd,
                    timeout_s=15.0,
                )
                if d_rc == 0:
                    if len(d_out) > max_diff_chars:
                        diff_text = d_out[:max_diff_chars]
                        truncated = True
                    else:
                        diff_text = d_out

            results.append(
                {
                    "path": rel_path,
                    "status": status_code,
                    "diff": diff_text,
                    "truncated": truncated,
                }
            )
        return results

    # ------------------------------------------------------------------
    # 低层单任务兼容 API（保留原有编排接口平滑可用）
    # ------------------------------------------------------------------

    async def create_task(
        self,
        *,
        project_root: str | Path,
        title: str,
        plan: PlanIR,
    ) -> TaskRecord:
        resolved_root = str(Path(project_root).resolve(strict=True))
        task = TaskRecord(
            task_id=f"task-{uuid.uuid4().hex[:10]}",
            project_root=resolved_root,
            title=title,
            status=TaskStatus.QUEUED,
            plan=plan,
        )
        return await self.ledger.create_task(task)

    async def refine_plan(self, task_id: str, updated_plan: PlanIR) -> TaskRecord:
        """多轮调整方案：仅在未冻结前允许修改 Plan IR。"""
        task = await self.ledger.get_task(task_id)
        if task is None:
            raise KeyError(f"任务不存在: {task_id}")
        if task.snapshot is not None:
            raise RuntimeError(f"任务 {task_id} 方案已冻结，禁止再修改 Plan IR")
        if task.status not in {
            TaskStatus.QUEUED,
            TaskStatus.PLANNING,
            TaskStatus.AWAITING_APPROVAL,
        }:
            raise RuntimeError(f"任务当前状态 {task.status.value} 不允许调整方案")
        return await self.ledger.update_task(task_id, plan=updated_plan)

    async def run_research_node(
        self,
        task_id: str,
        *,
        asset_links: list[AssetLink],
        research_node: NodeSpec,
        task_prompt: str,
    ) -> TaskRecord:
        """只读调研节点：不写业务代码，仅产出调研小回执并进入等待审批。"""
        if research_node.allowed_write_paths:
            raise ValueError("调研节点必须为只读节点（allowed_write_paths 必须为空）")

        task = await self.ledger.get_task(task_id)
        if task is None:
            raise KeyError(f"任务不存在: {task_id}")

        sm = _restore_machine(task.status)
        sm.start_planning()
        await self.ledger.update_task(task_id, status=_current_status(sm))

        snapshot = await self._build_snapshot(
            project_root=task.project_root,
            plan=task.plan,
            asset_links=asset_links,
            nodes={research_node.id: research_node},
        )
        req = self.compiler.compile(snapshot, research_node.id, task_prompt=task_prompt)
        out = await self.runner.run_node(req)
        log_path = self.ledger.write_node_log(task_id, research_node.id, out.raw_log)

        receipt = Receipt(
            node_id=research_node.id,
            status="ok" if out.ok else "failed",
            summary=out.summary,
            session_id=out.session_id,
            blocked_writes=out.blocked_writes,
            log_path=log_path,
        )
        await self.ledger.append_receipt(task_id, receipt)

        if not out.ok:
            sm.mark_failed()
            return await self.ledger.update_task(
                task_id,
                status=_current_status(sm),
                error_message=out.error or "只读调研节点失败",
            )

        sm.finish_planning()
        return await self.ledger.update_task(task_id, status=_current_status(sm))

    async def _build_snapshot(
        self,
        *,
        project_root: str,
        plan: PlanIR,
        asset_links: list[AssetLink],
        nodes: dict[str, NodeSpec],
    ) -> FrozenSnapshot:
        verifier = GitAssetVerifier(project_root)
        resolver = AssetResolver(project_root)
        reports = await verifier.verify_all(asset_links)
        report_map = {r.id: r for r in reports}

        broken = [
            r
            for r in reports
            if r.state in {GitVerifyState.BROKEN_LINK, GitVerifyState.OUT_OF_BOUNDS}
        ]
        if broken:
            details = "; ".join(f"{r.id}({r.state.value}): {r.error}" for r in broken)
            raise RuntimeError(f"资产链接校验未通过，拒绝冻结快照: {details}")

        parsed_assets = {}
        for link in asset_links:
            rep = report_map[link.id]
            parsed_assets[link.id] = resolver.load_asset(link, git_state=rep.state)

        git_head = await verifier.get_head_commit()
        return FrozenSnapshot(
            project_root=project_root,
            execution_cwd=project_root,
            git_head=git_head,
            plan=plan.model_copy(deep=True),
            acceptance_commands=merge_acceptance_commands(plan.acceptance_commands),
            assets=parsed_assets,
            nodes={k: v.model_copy(deep=True) for k, v in nodes.items()},
        )

    async def approve_and_execute(
        self,
        task_id: str,
        *,
        asset_links: list[AssetLink],
        implement_node: NodeSpec,
        task_prompt: str,
        scaffold_fn: ScaffoldFn | None = None,
        gates: list[GateFn] | None = None,
    ) -> TaskRecord:
        """方案确认后的确定性闭环：冻结快照 -> 骨架生成 -> 全新独立 Session 实施 -> 硬闸门验收。"""
        task = await self.ledger.get_task(task_id)
        if task is None:
            raise KeyError(f"任务不存在: {task_id}")

        async with self._get_workspace_lock(task.project_root):
            task = await self.ledger.get_task(task_id)
            assert task is not None
            sm = _restore_machine(task.status)

            try:
                snapshot = await self._build_snapshot(
                    project_root=task.project_root,
                    plan=task.plan,
                    asset_links=asset_links,
                    nodes={implement_node.id: implement_node},
                )
            except Exception as exc:
                sm.mark_blocked()
                return await self.ledger.update_task(
                    task_id,
                    status=_current_status(sm),
                    error_message=str(exc),
                )

            sm.approve_and_freeze()
            task = await self.ledger.update_task(
                task_id,
                status=_current_status(sm),
                snapshot=snapshot,
            )

            scaffold_artifacts: list[str] = []
            if scaffold_fn is not None:
                try:
                    sc_res = scaffold_fn(snapshot)
                    scaffold_artifacts = sc_res if isinstance(sc_res, list) else await sc_res
                except Exception as exc:
                    sm.mark_failed()
                    return await self.ledger.update_task(
                        task_id,
                        status=_current_status(sm),
                        error_message=f"骨架生成失败: {exc}",
                    )

            sm.start_implement()
            await self.ledger.update_task(task_id, status=_current_status(sm))

            compiled_req = self.compiler.compile(
                snapshot,
                implement_node.id,
                task_prompt=task_prompt,
                upstream_receipts=task.receipts,
            )
            out = await self.runner.run_node(compiled_req)
            log_path = self.ledger.write_node_log(task_id, implement_node.id, out.raw_log)

            if not out.ok:
                await self.ledger.append_receipt(
                    task_id,
                    Receipt(
                        node_id=implement_node.id,
                        status="failed",
                        summary=out.summary,
                        session_id=out.session_id,
                        artifacts=scaffold_artifacts,
                        blocked_writes=out.blocked_writes,
                        log_path=log_path,
                    ),
                )
                sm.mark_failed()
                return await self.ledger.update_task(
                    task_id,
                    status=_current_status(sm),
                    error_message=out.error or "实施节点执行失败",
                )

            sm.start_verify()
            await self.ledger.update_task(task_id, status=_current_status(sm))

            gate_results: list[GateCheckResult] = []
            for gate_fn in gates or []:
                g_res = gate_fn(snapshot)
                gate_results.append(g_res if isinstance(g_res, GateCheckResult) else await g_res)

            failed_gates = [g for g in gate_results if not g.passed]
            all_artifacts = list(dict.fromkeys([*scaffold_artifacts, *out.modified_files]))

            await self.ledger.append_receipt(
                task_id,
                Receipt(
                    node_id=implement_node.id,
                    status="ok" if not failed_gates else "blocked",
                    summary=out.summary,
                    session_id=out.session_id,
                    artifacts=all_artifacts,
                    blocked_writes=out.blocked_writes,
                    gate_results=gate_results,
                    unresolved=[f"{g.name}: {g.summary}" for g in failed_gates],
                    log_path=log_path,
                ),
            )

            if failed_gates:
                sm.mark_blocked()
                err = "; ".join(f"{g.name}: {g.summary}" for g in failed_gates)
                return await self.ledger.update_task(
                    task_id,
                    status=_current_status(sm),
                    error_message=f"出口闸门未通过: {err}",
                )

            sm.mark_done()
            return await self.ledger.update_task(
                task_id,
                status=_current_status(sm),
            )
