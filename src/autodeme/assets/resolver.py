"""基于安全路径解析、官方 Frontmatter 兼容与只读快照冻结的项目资产加载器。"""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Any

import frontmatter

from autodeme.models import AssetKind, AssetLink, GitVerifyState, ParsedAsset

# Skill 同级允许随快照冻结的辅助子目录
SKILL_RESOURCE_DIRS: tuple[str, ...] = ("references", "scripts", "assets")

# 为保证无记忆隔离（公理 4），显式忽略并剥离官方 Agent Frontmatter 的 memory 字段
IGNORED_FRONTMATTER_KEYS: frozenset[str] = frozenset({"memory"})


class AssetResolutionError(Exception):
    """资产解析失败（缺失、断链等）。"""


class PathBoundaryError(AssetResolutionError):
    """路径穿越或符号链接越界，超出受信任的项目根目录。"""


def ensure_within_root(project_root: Path, candidate: str | Path) -> Path:
    """解析真实物理路径并强制校验位于 project_root 内部。

    防御 `..` 路径穿越与指向项目根目录外部的符号链接。
    """
    base = project_root.resolve(strict=True)
    raw_path = Path(candidate)
    full = raw_path if raw_path.is_absolute() else (base / raw_path)

    # 先通过 lstat 语义检测断链（is_symlink() 不跟随目标，exists() 会跟随目标）
    if full.is_symlink() and not full.exists():
        raise AssetResolutionError(f"发现断链（broken symlink）: {candidate}")

    resolved = full.resolve(strict=False)
    try:
        resolved.relative_to(base)
    except ValueError as exc:
        raise PathBoundaryError(
            f"路径越界（拒绝访问项目根目录以外的目标）: {candidate} -> {resolved}"
        ) from exc

    return resolved


def parse_string_list(raw: Any) -> list[str]:
    """兼容 YAML 列表或逗号分隔字符串字段。"""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return []


def parse_allowed_tools(metadata: dict[str, Any]) -> list[str]:
    """从 SKILL.md / Agent Frontmatter 提取 allowed-tools / tools 列表。"""
    raw = metadata.get("allowed-tools") or metadata.get("allowed_tools") or metadata.get("tools")
    return parse_string_list(raw)


def _parse_optional_bool(raw: Any) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
    return None


def _parse_optional_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def compute_git_blob_sha1(content: bytes) -> str:
    """计算与 `git hash-object` 一致的 blob SHA-1（无需依赖外部进程即可精确比对）。"""
    header = f"blob {len(content)}\0".encode()
    return hashlib.sha1(header + content).hexdigest()


def _scan_skill_reference_files(project_root: Path, skill_file: Path) -> list[str]:
    """扫描 SKILL.md 同级 references/、scripts/、assets/ 下的安全文件清单（相对 Skill 目录）。"""
    skill_dir = skill_file.parent
    refs: list[str] = []
    for sub in SKILL_RESOURCE_DIRS:
        sub_dir = skill_dir / sub
        if not sub_dir.exists() or not sub_dir.is_dir():
            continue
        for item in sorted(sub_dir.rglob("*")):
            if item.is_dir():
                continue
            try:
                resolved = ensure_within_root(project_root, item)
            except AssetResolutionError:
                continue
            if resolved.is_file():
                try:
                    rel_to_skill = item.relative_to(skill_dir).as_posix()
                except ValueError:
                    rel_to_skill = resolved.relative_to(project_root).as_posix()
                refs.append(rel_to_skill)
    return refs


def scan_project_assets(project_root: str | Path) -> list[AssetLink]:
    """安全扫描项目 `.codebuddy/{rules,skills,agents}` 目录，生成规范化的 AssetLink 清单。"""
    root = Path(project_root).resolve(strict=True)
    codebuddy_dir = root / ".codebuddy"
    if not codebuddy_dir.exists() or not codebuddy_dir.is_dir():
        return []

    links: list[AssetLink] = []
    seen_ids: set[str] = set()

    def _register(kind: AssetKind, candidate: Path, base_id: str) -> None:
        try:
            resolved = ensure_within_root(root, candidate)
        except AssetResolutionError:
            return
        if not resolved.exists() or not resolved.is_file():
            return
        rel_posix = resolved.relative_to(root).as_posix()
        asset_id = base_id
        suffix = 2
        while asset_id in seen_ids:
            asset_id = f"{base_id}-{suffix}"
            suffix += 1
        seen_ids.add(asset_id)
        links.append(AssetLink(id=asset_id, kind=kind, rel_path=rel_posix))

    # 1. Rules: .codebuddy/rules/**/*.md (含 .mdc)
    rules_dir = codebuddy_dir / "rules"
    if rules_dir.exists() and rules_dir.is_dir():
        for rule_file in sorted(rules_dir.rglob("*")):
            if rule_file.is_dir() or rule_file.suffix.lower() not in {".md", ".mdc"}:
                continue
            rel_under = rule_file.relative_to(rules_dir).with_suffix("").as_posix()
            safe_id = f"rule:{rel_under.replace('/', '.')}"
            _register(AssetKind.RULE, rule_file, safe_id)

    # 2. Skills: .codebuddy/skills/*/SKILL.md
    skills_dir = codebuddy_dir / "skills"
    if skills_dir.exists() and skills_dir.is_dir():
        for skill_md in sorted(skills_dir.rglob("SKILL.md")):
            if skill_md.is_dir():
                continue
            skill_name = skill_md.parent.name
            _register(AssetKind.SKILL, skill_md, f"skill:{skill_name}")

    # 3. Agents: .codebuddy/agents/*.md
    agents_dir = codebuddy_dir / "agents"
    if agents_dir.exists() and agents_dir.is_dir():
        for agent_file in sorted(agents_dir.glob("*.md")):
            if agent_file.is_dir():
                continue
            _register(AssetKind.AGENT, agent_file, f"agent:{agent_file.stem}")

    return links


def freeze_assets_to_dir(
    project_root: str | Path,
    parsed_assets: dict[str, ParsedAsset],
    dest_dir: str | Path,
) -> dict[str, str]:
    """将冻结资产（含 Skill 的 references/scripts/assets 目录）硬拷贝到只读快照目录。

    确保运行期模型按需 Read 时读到的是不可变快照，不受项目工作区后续改动影响。
    返回 {asset_id: frozen_abs_path}，并同步回写每个 ParsedAsset.frozen_path。
    """
    root = Path(project_root).resolve(strict=True)
    target_root = Path(dest_dir).resolve(strict=False)
    target_root.mkdir(parents=True, exist_ok=True)

    frozen_map: dict[str, str] = {}

    def _copy_readonly(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            os.chmod(dst, 0o644)
        shutil.copy2(src, dst)
        os.chmod(dst, 0o444)

    for asset_id, asset in parsed_assets.items():
        # 跳过内置虚拟预设（preset://...）
        if asset.rel_path.startswith("preset://") or asset.resolved_path.startswith("preset://"):
            continue

        src_file = ensure_within_root(root, asset.rel_path)
        if not src_file.exists() or not src_file.is_file():
            raise AssetResolutionError(f"冻结资产源文件缺失: {asset.rel_path}")

        rel_posix = src_file.relative_to(root)
        dst_file = target_root / rel_posix
        _copy_readonly(src_file, dst_file)

        # 若为 Skill，连同同级 references/scripts/assets 附属文件一并冻结拷贝
        if asset.kind == AssetKind.SKILL and asset.reference_files:
            skill_src_dir = src_file.parent
            skill_dst_dir = dst_file.parent
            for ref_rel in asset.reference_files:
                ref_src = ensure_within_root(root, skill_src_dir / ref_rel)
                if ref_src.exists() and ref_src.is_file():
                    ref_dst = skill_dst_dir / ref_rel
                    _copy_readonly(ref_src, ref_dst)

        frozen_abs = str(dst_file.resolve())
        asset.frozen_path = frozen_abs
        frozen_map[asset_id] = frozen_abs

    return frozen_map


class AssetResolver:
    """按链接安全读取项目内的 rules / skills / agents 文件并解析官方 Frontmatter。"""

    def __init__(self, project_root: str | Path) -> None:
        self.project_root = Path(project_root).resolve(strict=True)

    def resolve_link(self, link: AssetLink) -> Path:
        resolved = ensure_within_root(self.project_root, link.rel_path)
        if not resolved.exists() or not resolved.is_file():
            raise AssetResolutionError(f"资产文件不存在: {link.rel_path}")
        return resolved

    def load_asset(
        self,
        link: AssetLink,
        git_state: GitVerifyState = GitVerifyState.CLEAN,
    ) -> ParsedAsset:
        """读取并解析 Markdown + YAML Frontmatter，生成不可变快照对象。

        兼容 `.codebuddy/agents/*.md`、Rules（`alwaysApply`/`globs`/`paths`）与
        Skills（`SKILL.md` + `references/`/`scripts/`/`assets/`）。
        显式忽略并移除 `memory` 字段，杜绝跨会话记忆污染。
        """
        resolved = self.resolve_link(link)
        raw_bytes = resolved.read_bytes()
        blob_hash = compute_git_blob_sha1(raw_bytes)
        text = raw_bytes.decode("utf-8")

        post = frontmatter.loads(text)
        raw_metadata = dict(post.metadata) if isinstance(post.metadata, dict) else {}
        # 显式忽略 memory 字段（公理 4：无隐式记忆污染）
        metadata = {
            k: v for k, v in raw_metadata.items() if str(k).lower() not in IGNORED_FRONTMATTER_KEYS
        }
        body = post.content.strip()

        description = str(metadata.get("description") or "").strip()
        always_apply = _parse_optional_bool(
            metadata.get("alwaysApply")
            if "alwaysApply" in metadata
            else metadata.get("always_apply")
        )
        globs = parse_string_list(metadata.get("globs") or metadata.get("paths"))
        model = str(metadata["model"]).strip() if metadata.get("model") else None
        tools = parse_string_list(metadata.get("tools"))
        allowed_tools = parse_allowed_tools(metadata)
        disallowed_tools = parse_string_list(
            metadata.get("disallowedTools")
            or metadata.get("disallowed_tools")
            or metadata.get("disallowed-tools")
        )
        permission_mode_raw = metadata.get("permissionMode") or metadata.get("permission_mode")
        permission_mode = str(permission_mode_raw).strip() if permission_mode_raw else None
        skills = parse_string_list(metadata.get("skills"))
        max_turns = _parse_optional_int(
            metadata.get("maxTurns") if "maxTurns" in metadata else metadata.get("max_turns")
        )
        effort = str(metadata["effort"]).strip() if metadata.get("effort") else None

        reference_files: list[str] = []
        if link.kind == AssetKind.SKILL:
            reference_files = _scan_skill_reference_files(self.project_root, resolved)

        return ParsedAsset(
            id=link.id,
            kind=link.kind,
            rel_path=link.rel_path,
            resolved_path=str(resolved),
            metadata=metadata,
            description=description,
            always_apply=always_apply,
            globs=globs,
            model=model,
            tools=tools,
            allowed_tools=allowed_tools,
            disallowed_tools=disallowed_tools,
            permission_mode=permission_mode,
            skills=skills,
            max_turns=max_turns,
            effort=effort,
            reference_files=reference_files,
            char_count=len(body),
            body=body,
            blob_hash=blob_hash,
            git_state=git_state,
        )
