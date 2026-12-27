"""渐进式披露上下文编译器：将冻结快照与节点规格编译为隔离的 SDK 运行请求。"""

from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, Field

from autodeme.assets.resolver import AssetResolutionError, ensure_within_root
from autodeme.db.spec import DbAccessMode, db_mcp_tools_for_mode
from autodeme.e2e.spec import E2E_MCP_TOOLS
from autodeme.models import (
    AssetBinding,
    FrozenSnapshot,
    LoadStrategy,
    NodeSpec,
    ParsedAsset,
    Receipt,
)
from autodeme.semantic.spec import LSP_MCP_TOOL_NAMES

# 按白名单显式透传的认证与端点路由环境变量（清理其余宿主环境污染）
DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "CODEBUDDY_API_KEY",
    "CODEBUDDY_AUTH_TOKEN",
    "CODEBUDDY_INTERNET_ENVIRONMENT",
    "CODEBUDDY_BASE_URL",
    "CODEBUDDY_CODE_PATH",
)


def _path_matches_glob(rel_path: str, pattern: str) -> bool:
    """支持标准 fnmatch / PurePosixPath.match 以及 `dir/**` 风格的通配符匹配。"""
    norm_path = rel_path.lstrip("./")
    norm_pat = pattern.strip().lstrip("./")
    if not norm_pat:
        return False
    if fnmatch.fnmatch(norm_path, norm_pat):
        return True
    try:
        if PurePosixPath(norm_path).match(norm_pat):
            return True
    except ValueError:
        pass
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        if norm_path == prefix or norm_path.startswith(f"{prefix}/"):
            return True
    if norm_pat.startswith("**/"):
        sub_pat = norm_pat[3:]
        if fnmatch.fnmatch(norm_path, sub_pat):
            return True
    return False


def _rule_matches_target_files(globs: list[str], target_files: list[str]) -> bool:
    if not globs or not target_files:
        return True
    for target in target_files:
        for pat in globs:
            if _path_matches_glob(target, pat):
                return True
    return False


def merge_acceptance_commands(*command_lists: list[str]) -> list[str]:
    """合并并去重多组出口验收命令，过滤空白项并保持原有顺序。"""
    merged: list[str] = []
    seen: set[str] = set()
    for commands in command_lists:
        for raw_cmd in commands:
            cmd = raw_cmd.strip()
            if cmd and cmd not in seen:
                seen.add(cmd)
                merged.append(cmd)
    return merged


def _asset_summary_line(asset: ParsedAsset) -> str:
    if asset.description:
        return asset.description
    for line in asset.body.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:120]
    return asset.rel_path


_SENSITIVE_SUFFIXES: tuple[str, ...] = (".pem", ".key", ".cookies", ".har")
_SENSITIVE_ENV_KEY_SUFFIXES: tuple[str, ...] = (
    "_PASSWORD",
    "_PASSWD",
    "_SECRET",
    "_DSN",
    "_DB_URL",
)
_SENSITIVE_ENV_KEYS: frozenset[str] = frozenset(
    {"DATABASE_URL", "DB_URL", "DB_PASSWORD", "JDBC_URL", "REDIS_URL", "MONGODB_URI"}
)


def _is_sensitive_read_path(path: Path) -> bool:
    name = path.name.lower()
    posix = path.as_posix().lower()
    if name == ".env":
        return True
    if name.startswith(".env.") and name != ".env.example":
        return True
    if name in {"cookies.txt", "vault.enc", "master.key"}:
        return True
    if "storagestate" in name and name.endswith(".json"):
        return True
    if "playwright/.auth/" in posix or "/.autodeme/auth/" in posix:
        return True
    return name.endswith(_SENSITIVE_SUFFIXES)


def _is_sensitive_env_key(key: str) -> bool:
    upper = key.upper()
    if upper in _SENSITIVE_ENV_KEYS:
        return True
    return upper.endswith(_SENSITIVE_ENV_KEY_SUFFIXES)


class PathGuard:
    """运行时路径边界校验器：支持只读快照目录、跨 OS 会话临时目录、内置系统保护目录与写白名单。"""

    def __init__(
        self,
        project_root: str | Path,
        allowed_write_paths: list[str] | None = None,
        forbidden_paths: list[str] | None = None,
        allowed_read_roots: list[str | Path] | None = None,
        allowed_temp_roots: list[str | Path] | None = None,
        allowed_artifact_files: list[str | Path] | None = None,
    ) -> None:
        self.project_root = Path(project_root).resolve(strict=True)

        # 未显式收窄（None）时默认允许写入项目工作区本身（["."]）；显式传 [] 表示严格只读节点
        effective_write_paths = ["."] if allowed_write_paths is None else allowed_write_paths
        self.allowed_write_roots = [
            ensure_within_root(self.project_root, p) for p in effective_write_paths
        ]
        self.forbidden_roots = [
            ensure_within_root(self.project_root, p) for p in (forbidden_paths or [])
        ]
        self.allowed_artifact_files: set[Path] = {
            (Path(p) if Path(p).is_absolute() else (self.project_root / p)).resolve(strict=False)
            for p in (allowed_artifact_files or [])
        }

        # 内置系统保护目录：严禁代理改写 .git 与只读快照目录
        self.system_protected_roots: list[Path] = [
            (self.project_root / ".git").resolve(strict=False),
            (self.project_root / ".autodeme" / "snapshots").resolve(strict=False),
        ]

        # 跨 OS 会话专属临时目录（可写节点可读写，只读节点仅可读）
        temp_roots: list[Path] = []
        for raw_tmp in allowed_temp_roots or []:
            resolved_t = Path(raw_tmp).resolve(strict=False)
            if resolved_t not in temp_roots:
                temp_roots.append(resolved_t)
        self.allowed_temp_roots = temp_roots

        read_roots: list[Path] = [self.project_root]
        readonly_snapshot_roots: list[Path] = []
        for raw_root in allowed_read_roots or []:
            resolved_r = Path(raw_root).resolve(strict=False)
            if resolved_r not in read_roots:
                read_roots.append(resolved_r)
            if (
                resolved_r != self.project_root
                and resolved_r not in self.allowed_temp_roots
                and resolved_r not in readonly_snapshot_roots
            ):
                readonly_snapshot_roots.append(resolved_r)
        for resolved_t in self.allowed_temp_roots:
            if resolved_t not in read_roots:
                read_roots.append(resolved_t)
        self.allowed_read_roots = read_roots
        self.readonly_roots = readonly_snapshot_roots

    @staticmethod
    def _matches_any(target: Path, roots: list[Path]) -> bool:
        for root in roots:
            if target == root:
                return True
            try:
                target.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def check_read(self, candidate: str | Path) -> tuple[bool, str]:
        """校验读目标：允许项目根目录、只读快照目录与会话临时目录，拒绝断链与越界逃逸。"""
        raw = Path(candidate)
        full = raw if raw.is_absolute() else (self.project_root / raw)
        if full.is_symlink() and not full.exists():
            return False, f"发现断链（broken symlink）: {candidate}"

        resolved = full.resolve(strict=False)
        if _is_sensitive_read_path(resolved):
            return (
                False,
                f"拒绝读取敏感凭证文件（.env* / *.pem / *.key）: {candidate}",
            )
        if self._matches_any(resolved, self.allowed_read_roots):
            return True, str(resolved)
        return (
            False,
            "读取路径越界（不在项目目录、只读快照目录或会话临时目录内）: "
            f"{candidate} -> {resolved}",
        )

    def check_write(self, candidate: str | Path) -> tuple[bool, str]:
        """校验写目标：拦截只读快照与 .git，支持项目工作区白名单及跨 OS 会话临时目录。"""
        raw = Path(candidate)
        full = raw if raw.is_absolute() else (self.project_root / raw)
        if full.is_symlink() and not full.exists():
            return False, f"发现断链（broken symlink）: {candidate}"

        resolved_candidate = full.resolve(strict=False)

        # 1. 显式阻断任何试图修改冻结只读快照目录
        if self._matches_any(resolved_candidate, self.readonly_roots):
            return False, f"目标路径位于只读快照目录内，严格禁止写入: {resolved_candidate}"

        # 2. 显式阻断内置系统保护目录（.git 与 .autodeme/snapshots）
        if self._matches_any(resolved_candidate, self.system_protected_roots):
            return (
                False,
                "目标路径命中内置系统保护目录（.git / .autodeme/snapshots），严格禁止写入: "
                f"{resolved_candidate}",
            )

        # 2.5. 精确放行任务声明的产物文件（仍受上述只读快照与系统保护目录约束）
        if resolved_candidate in self.allowed_artifact_files:
            return True, str(resolved_candidate)

        # 3. 只读节点严格拒绝任何写入
        if not self.allowed_write_roots:
            return (
                False,
                f"当前节点为只读节点（allowed_write_paths 为空），拒绝写入: {resolved_candidate}",
            )

        # 4. 允许写入会话专属跨 OS 临时目录（同时防止软链指向临时目录外）
        if self._matches_any(resolved_candidate, self.allowed_temp_roots):
            return True, str(resolved_candidate)

        # 5. 其余写路径必须严格落在项目根目录内
        try:
            resolved = ensure_within_root(self.project_root, candidate)
        except AssetResolutionError as exc:
            return False, str(exc)

        if self._matches_any(resolved, self.forbidden_roots):
            return False, f"目标路径命中禁改区（forbidden_paths）: {resolved}"

        if not self._matches_any(resolved, self.allowed_write_roots):
            return False, f"目标路径不在写白名单内: {resolved}"

        return True, str(resolved)


class CompiledNodeRequest(BaseModel):
    """编译后的节点执行规格（与底层 SDK 解耦）。"""

    node_id: str
    cwd: str
    model: str
    system_prompt: str
    task_prompt: str
    tools: list[str]
    allowed_tools: list[str]
    disallowed_tools: list[str]
    permission_mode: str
    max_turns: int
    allowed_read_roots: list[str] = Field(default_factory=list)
    allowed_write_paths: list[str]
    allowed_temp_paths: list[str] = Field(default_factory=list)
    allowed_artifact_files: list[str] = Field(default_factory=list)
    forbidden_paths: list[str]
    env: dict[str, str] = Field(default_factory=dict)
    setting_sources: None = None
    persist_session: bool = False
    inlined_assets: list[str] = Field(default_factory=list)
    indexed_assets: list[str] = Field(default_factory=list)
    pruned_assets: list[str] = Field(default_factory=list)
    lsp_enabled: bool = False
    lsp_tool_names: list[str] = Field(default_factory=list)
    reference_repos: list[dict[str, object]] = Field(default_factory=list)
    db_enabled: bool = False
    db_profile_id: str | None = None
    db_access_mode: str = DbAccessMode.NONE.value
    db_tool_names: list[str] = Field(default_factory=list)
    e2e_enabled: bool = False
    e2e_target_id: str | None = None
    e2e_auth_profile_id: str | None = None
    e2e_tool_names: list[str] = Field(default_factory=list)


class NodeCompiler:
    """渐进式披露上下文编译器：将「冻结快照 + 当前节点 + 上游小回执」编译为确定性 SDK 参数。"""

    def __init__(
        self,
        extra_env: dict[str, str] | None = None,
        env_allowlist: tuple[str, ...] = DEFAULT_ENV_ALLOWLIST,
        inline_char_budget: int = 6000,
        total_prompt_budget: int = 24000,
    ) -> None:
        self.extra_env = extra_env or {}
        self.env_allowlist = env_allowlist
        self.inline_char_budget = inline_char_budget
        self.total_prompt_budget = total_prompt_budget

    def _build_clean_env(self, env_overrides: dict[str, str] | None = None) -> dict[str, str]:
        env: dict[str, str] = {}
        for key in self.env_allowlist:
            val = os.environ.get(key)
            if val:
                env[key] = val
        env.update(self.extra_env)
        if env_overrides:
            blocked_keys = sorted(k for k in env_overrides if _is_sensitive_env_key(k))
            if blocked_keys:
                raise ValueError(
                    "禁止通过 env_overrides 向代理子进程注入数据库/敏感凭证变量: "
                    + ", ".join(blocked_keys)
                )
            env.update(env_overrides)
            # 显式注入端点 API Key 时剥离宿主 AUTH_TOKEN，防优先级覆盖串号
            if (
                env_overrides.get("CODEBUDDY_API_KEY")
                and "CODEBUDDY_AUTH_TOKEN" not in env_overrides
            ):
                env.pop("CODEBUDDY_AUTH_TOKEN", None)
        return env

    @staticmethod
    def _resolve_bindings(
        bindings: list[AssetBinding],
        fallback_ids: list[str],
    ) -> list[AssetBinding]:
        if bindings:
            return bindings
        return [AssetBinding(asset_id=aid, load_strategy=LoadStrategy.AUTO) for aid in fallback_ids]

    def _should_inline(
        self,
        asset: ParsedAsset,
        strategy: LoadStrategy,
        used_chars: int,
    ) -> bool:
        if strategy == LoadStrategy.INLINE:
            return True
        if strategy == LoadStrategy.INDEX_ONLY:
            return False
        # AUTO 策略：显式 alwaysApply: false 降级为索引；超单条或总预算则降级为索引
        if asset.always_apply is False:
            return False
        body_len = len(asset.body)
        if body_len > self.inline_char_budget:
            return False
        return (used_chars + body_len) <= self.total_prompt_budget

    def compile(
        self,
        snapshot: FrozenSnapshot,
        node_id: str,
        *,
        task_prompt: str,
        upstream_receipts: list[Receipt] | None = None,
        env_overrides: dict[str, str] | None = None,
        temp_dir: str | Path | None = None,
        allowed_artifact_files: list[str] | None = None,
    ) -> CompiledNodeRequest:
        if node_id not in snapshot.nodes:
            raise KeyError(f"冻结快照中不存在节点定义: {node_id}")

        node: NodeSpec = snapshot.nodes[node_id]
        sections: list[str] = []
        used_chars = 0
        inlined_assets: list[str] = []
        indexed_assets: list[str] = []
        pruned_assets: list[str] = []

        # 1. Agent 角色定义
        if node.agent_asset_id in snapshot.assets:
            agent_body = snapshot.assets[node.agent_asset_id].body
            sections.append(agent_body)
            used_chars += len(agent_body)

        # 2. 绑定的 Rules（支持 globs 剪枝 + 渐进式披露）
        rule_bindings = self._resolve_bindings(node.rule_bindings, node.rule_asset_ids)
        inlined_rules: list[str] = []
        indexed_rules: list[str] = []

        for binding in rule_bindings:
            asset = snapshot.assets.get(binding.asset_id)
            if asset is None:
                continue

            # 按 globs / paths 剪枝无关模块的规约
            if (
                binding.load_strategy != LoadStrategy.INLINE
                and asset.globs
                and snapshot.plan.target_files
                and not _rule_matches_target_files(asset.globs, snapshot.plan.target_files)
            ):
                pruned_assets.append(asset.id)
                continue

            if self._should_inline(asset, binding.load_strategy, used_chars):
                chunk = f"### Rule: {asset.id}\n{asset.body}"
                inlined_rules.append(chunk)
                used_chars += len(chunk)
                inlined_assets.append(asset.id)
            else:
                read_path = asset.frozen_path or asset.resolved_path
                summary = _asset_summary_line(asset)
                indexed_rules.append(
                    f"- `{asset.id}`（{asset.char_count} 字符）：{summary}\n"
                    f"  按需使用 `Read` 读取只读快照：`{read_path}`"
                )
                indexed_assets.append(asset.id)

        if inlined_rules:
            sections.append("## 强制项目规约 (Rules - 已内联)\n" + "\n\n".join(inlined_rules))
        if indexed_rules:
            sections.append(
                "## 按需查阅项目规约 (Rules - 渐进式索引，请按需 Read)\n" + "\n".join(indexed_rules)
            )

        # 3. 绑定的 Skills（SKILL.md 按预算披露；references/scripts/assets 永不内联）
        skill_bindings = self._resolve_bindings(node.skill_bindings, node.skill_asset_ids)
        inlined_skills: list[str] = []
        indexed_skills: list[str] = []
        skill_tools: list[str] = []

        for binding in skill_bindings:
            asset = snapshot.assets.get(binding.asset_id)
            if asset is None:
                continue
            skill_tools.extend(asset.allowed_tools)

            read_path = asset.frozen_path or asset.resolved_path
            skill_base_dir = Path(read_path).parent
            ref_lines = [
                f"  - `{ref}` -> `{skill_base_dir / ref}`" for ref in asset.reference_files
            ]
            ref_block = ""
            if ref_lines:
                ref_block = (
                    "\n附属参考文件（未内联，按需使用 `Read` 读取只读快照）：\n"
                    + "\n".join(ref_lines)
                )

            if self._should_inline(asset, binding.load_strategy, used_chars):
                chunk = f"### Skill: {asset.id}\n{asset.body}{ref_block}"
                inlined_skills.append(chunk)
                used_chars += len(asset.body)
                inlined_assets.append(asset.id)
            else:
                summary = _asset_summary_line(asset)
                indexed_skills.append(
                    f"- `{asset.id}`（{asset.char_count} 字符）：{summary}\n"
                    f"  按需使用 `Read` 读取只读快照：`{read_path}`{ref_block}"
                )
                indexed_assets.append(asset.id)

        if inlined_skills:
            sections.append("## 绑定技能 (Skills - 已内联)\n" + "\n\n".join(inlined_skills))
        if indexed_skills:
            sections.append(
                "## 按需查阅技能 (Skills - 渐进式索引，请按需 Read)\n" + "\n".join(indexed_skills)
            )

        # 4. 冻结的 Plan IR 摘要与约束置尾（Constraint Pinning）
        plan_json = json.dumps(snapshot.plan.model_dump(), ensure_ascii=False, indent=2)
        sections.append(f"## 冻结方案快照 (Plan IR)\n```json\n{plan_json}\n```")

        # 4.1 可选优先关注模块/文件（减少全仓 grep）
        focus_items = list(
            dict.fromkeys([p.strip() for p in snapshot.plan.focus_paths if p.strip()])
        )
        if snapshot.plan.reference_module and snapshot.plan.reference_module.strip():
            ref_mod = snapshot.plan.reference_module.strip()
            if ref_mod not in focus_items:
                focus_items.insert(0, ref_mod)
        if focus_items:
            focus_lines = "\n".join(f"- `{item}`" for item in focus_items)
            sections.append(
                "## 优先关注模块 / 文件\n"
                "用户标注了优先关注路径，请优先直接 `Read` 这些模块/文件以减少全仓 `grep`：\n"
                f"{focus_lines}"
            )

        if snapshot.pre_context_digest.strip():
            digest_text = snapshot.pre_context_digest.strip()
            max_digest_chars = 8000
            if len(digest_text) > max_digest_chars:
                digest_text = digest_text[: max_digest_chars - 3] + "..."
            sections.append(f"## 项目结构精简摘要（L1 切片，确定性预分析）\n{digest_text}")

        if upstream_receipts:
            receipt_lines = [
                f"- [{r.node_id}] status={r.status}: {r.summary} (artifacts={r.artifacts})"
                for r in upstream_receipts
            ]
            sections.append("## 上游结构化回执\n" + "\n".join(receipt_lines))

        pinned_commands = merge_acceptance_commands(
            snapshot.acceptance_commands,
            snapshot.plan.acceptance_commands,
        )
        if pinned_commands:
            cmd_lines = "\n".join(f"- `{cmd}`" for cmd in pinned_commands)
            sections.append(
                "## 出口验收闸门（硬约束，完成后编排器将自动执行）\n"
                f"{cmd_lines}\n"
                "请确保实现满足上述全部命令的零错误退出码；不可跳过。"
            )

        execution_cwd = snapshot.execution_cwd or snapshot.project_root
        raw_temp_dir = temp_dir if temp_dir is not None else snapshot.temp_dir
        allowed_temp_paths: list[str] = []
        if raw_temp_dir:
            allowed_temp_paths.append(str(Path(raw_temp_dir).resolve(strict=False)))

        if not node.allowed_write_paths:
            write_scope = "（无，严格只读）"
        elif node.allowed_write_paths == ["."]:
            write_scope = "项目工作区目录（自动拦截 .git 与只读快照目录）"
        else:
            write_scope = ", ".join(node.allowed_write_paths)
        forbid_scope = ", ".join(snapshot.plan.forbidden_paths) or "（无）"
        snapshot_note = (
            f"\n- 冻结只读快照目录（可 Read，严禁写入）：{snapshot.snapshot_assets_dir}"
            if snapshot.snapshot_assets_dir
            else ""
        )
        temp_note = (
            f"\n- 跨平台会话临时目录（TMPDIR/TEMP/TMP）：{allowed_temp_paths[0]}"
            if allowed_temp_paths
            else ""
        )
        sections.append(
            "## 运行边界（硬约束，运行时强制拦截）\n"
            f"- 工作目录：{execution_cwd}\n"
            f"- 允许写入路径：{write_scope}\n"
            f"- 严禁修改路径：{forbid_scope}{snapshot_note}{temp_note}\n"
            "- 项目根目录之外（不含会话临时目录）及 .git/ 目录由后台硬拦截，禁止越界写入。\n"
            "- 禁止执行 git commit / push / merge。"
        )

        # 判定是否在本节点启用只读语义 LSP 工具（排除 __title__ 等轻量辅助节点）
        lsp_enabled = node.id != "__title__" and (
            node.enable_lsp if node.enable_lsp is not None else snapshot.lsp_enabled
        )
        lsp_tool_names: list[str] = []
        if lsp_enabled:
            lsp_tool_names = list(snapshot.lsp_tools or LSP_MCP_TOOL_NAMES)
            sections.append(
                "## 只读语义检索工具（LSP）\n"
                "可用只读语义工具：\n"
                + "\n".join(f"- `{name}`" for name in lsp_tool_names)
                + "\n优先使用语义工具定位符号定义、引用与诊断，减少盲目 grep。"
                "若在批量修改或回退枚举/接口签名后发现诊断与磁盘文件内容不一致"
                "（如 jdtls 旧索引残留报错），先调用 `mcp__autodeme_lsp__lsp_refresh` "
                "刷新语言服务器索引后再复查。"
                "所有查询严格只读且受路径边界校验，越界路径会被后台拦截。"
            )

        # 判定是否在本节点启用只读数据库凭证代理 MCP 工具（排除 __title__ 等轻量辅助节点）
        db_allowed_by_snapshot = (
            bool(snapshot.db_profile_id) and snapshot.db_access_mode != DbAccessMode.NONE
        )
        db_enabled = (
            node.id != "__title__"
            and db_allowed_by_snapshot
            and (node.enable_db if node.enable_db is not None else True)
        )
        db_tool_names: list[str] = []
        if db_enabled:
            db_tool_names = list(
                snapshot.db_tools or db_mcp_tools_for_mode(snapshot.db_access_mode)
            )
            mode_desc = (
                "仅结构元数据（严禁查询业务行）"
                if snapshot.db_access_mode == DbAccessMode.SCHEMA_ONLY
                else "受限只读查询（强制单条 SELECT、LIMIT 截断与敏感列脱敏）"
            )
            sections.append(
                "## 只读数据库凭证代理工具（DB Broker）\n"
                f"当前会话数据库授权粒度：`{snapshot.db_access_mode.value}`（{mode_desc}）。\n"
                "可用只读数据库工具：\n"
                + "\n".join(f"- `{name}`" for name in db_tool_names)
                + "\n连接凭证由宿主机代理安全保管，绝不向你透传密码、IP 或连接串；"
                "严禁在 Bash 中直接调用数据库客户端或读取 `.env*`。"
            )

        # 判定是否在本节点启用窄 E2E 验收 MCP 工具（排除 __title__ 等轻量辅助节点）
        e2e_allowed_by_snapshot = bool(snapshot.e2e_target_id)
        e2e_enabled = (
            node.id != "__title__"
            and e2e_allowed_by_snapshot
            and (node.enable_e2e if node.enable_e2e is not None else snapshot.e2e_enabled)
        )
        e2e_tool_names: list[str] = []
        if e2e_enabled:
            e2e_tool_names = list(snapshot.e2e_tools or E2E_MCP_TOOLS)
            sections.append(
                "## 端到端验收工具（E2E MCP）\n"
                "可用窄 E2E 工具：\n"
                + "\n".join(f"- `{name}`" for name in e2e_tool_names)
                + "\n所有访问受 origin 白名单、高危认证路由黑名单及步数/截图预算约束；"
                "严禁在 Bash 中直接读取 `storageState` / `.har` / `.cookies`。"
            )

        # 工具收敛：合并节点 tools 与 skill 工具，剔除 disallowed_tools 与只读节点的写工具
        effective_tools = list(
            dict.fromkeys(
                [*node.tools, *skill_tools, *lsp_tool_names, *db_tool_names, *e2e_tool_names]
            )
        )
        if node.disallowed_tools:
            disallowed_set = set(node.disallowed_tools)
            effective_tools = [t for t in effective_tools if t not in disallowed_set]
        if not node.allowed_write_paths:
            effective_tools = [
                t for t in effective_tools if t not in {"Write", "Edit", "MultiEdit"}
            ]

        allowed_read_roots = [execution_cwd]
        if snapshot.snapshot_assets_dir and snapshot.snapshot_assets_dir not in allowed_read_roots:
            allowed_read_roots.append(snapshot.snapshot_assets_dir)

        reference_repo_summaries: list[dict[str, object]] = []
        if snapshot.reference_repos and node.id != "__title__":
            ref_lines: list[str] = []
            for ref in snapshot.reference_repos:
                norm_ref_root = str(Path(ref.root_path).resolve(strict=False))
                if norm_ref_root not in allowed_read_roots:
                    allowed_read_roots.append(norm_ref_root)
                reference_repo_summaries.append(
                    {
                        "alias": ref.alias,
                        "root_path": norm_ref_root,
                        "purpose": ref.purpose,
                        "enable_lsp": ref.enable_lsp,
                    }
                )
                purpose_part = f"（用途：{ref.purpose}）" if ref.purpose else ""
                if ref.enable_lsp:
                    lsp_tip = f'已启用只读 LSP，查询时传 `repo="{ref.alias}"`'
                else:
                    lsp_tip = "未启用 LSP，可按需只读 `Read` / `Grep`"
                ref_lines.append(f"- `[{ref.alias}]` `{norm_ref_root}`{purpose_part} — {lsp_tip}")
            sections.append(
                "## 只读参考仓库（Reference Repos，严格只读）\n"
                + "\n".join(ref_lines)
                + "\n约束：\n"
                "- 上述参考仓库**严格只读**，严禁写入或修改其中任何文件；\n"
                "- 严禁盲目照搬旧仓库的历史规则、过时模式或代码风格；\n"
                "- 引用参考仓库证据时必须使用 `[<alias>] path:Lxx` 前缀标注来源；\n"
                "- 参考仓库内的 `.codebuddy/` 资产不会被自动加载，请勿假设其规约已生效。"
            )

        clean_env = self._build_clean_env(env_overrides)
        if allowed_temp_paths:
            temp_str = allowed_temp_paths[0]
            clean_env["TMPDIR"] = temp_str
            clean_env["TEMP"] = temp_str
            clean_env["TMP"] = temp_str

        artifact_files = [
            str(Path(p).resolve(strict=False)) for p in (allowed_artifact_files or [])
        ]
        for af in artifact_files:
            parent_dir = str(Path(af).parent)
            if parent_dir not in allowed_read_roots:
                allowed_read_roots.append(parent_dir)

        return CompiledNodeRequest(
            node_id=node.id,
            cwd=execution_cwd,
            model=node.model,
            system_prompt="\n\n".join(sections),
            task_prompt=task_prompt,
            tools=effective_tools,
            allowed_tools=list(node.allowed_tools),
            disallowed_tools=list(node.disallowed_tools),
            permission_mode=node.permission_mode,
            max_turns=node.max_turns,
            allowed_read_roots=allowed_read_roots,
            allowed_write_paths=list(node.allowed_write_paths),
            allowed_temp_paths=allowed_temp_paths,
            forbidden_paths=list(snapshot.plan.forbidden_paths),
            env=clean_env,
            setting_sources=None,
            persist_session=False,
            inlined_assets=inlined_assets,
            indexed_assets=indexed_assets,
            pruned_assets=pruned_assets,
            lsp_enabled=lsp_enabled,
            lsp_tool_names=lsp_tool_names,
            reference_repos=reference_repo_summaries,
            db_enabled=db_enabled,
            db_profile_id=snapshot.db_profile_id if db_enabled else None,
            db_access_mode=(
                snapshot.db_access_mode.value if db_enabled else DbAccessMode.NONE.value
            ),
            db_tool_names=db_tool_names,
            e2e_enabled=e2e_enabled,
            e2e_target_id=snapshot.e2e_target_id if e2e_enabled else None,
            e2e_auth_profile_id=snapshot.e2e_auth_profile_id if e2e_enabled else None,
            e2e_tool_names=e2e_tool_names,
            allowed_artifact_files=artifact_files,
        )
