"""内置预设子代理（从包内 Markdown 资源加载）与默认工作流阶段模板。"""

from __future__ import annotations

from importlib import resources

import frontmatter

from autodeme.assets.resolver import compute_git_blob_sha1
from autodeme.models import (
    AssetKind,
    GitVerifyState,
    ParsedAsset,
    StageDefinition,
    StageMode,
)

# 保持展示顺序稳定（与原预设字典顺序一致）
_PRESET_AGENT_ORDER: tuple[str, ...] = (
    "req-analyst",
    "architect",
    "code-planner",
    "test-planner",
    "implementer",
    "verifier",
    "git-committer",
)


def _load_preset_agent_from_md(agent_id: str) -> ParsedAsset:
    """使用 importlib.resources + python-frontmatter 读取包内预设代理定义。"""
    pkg_dir = resources.files("autodeme.assets").joinpath("preset_agents")
    md_file = pkg_dir.joinpath(f"{agent_id}.md")
    raw_text = md_file.read_text(encoding="utf-8")
    post = frontmatter.loads(raw_text)
    meta = dict(post.metadata or {})
    clean_body = (post.content or "").strip()

    name = str(meta.get("name") or agent_id).strip()
    description = str(meta.get("description") or "").strip()
    tools = [str(t) for t in (meta.get("tools") or [])]
    disallowed = [str(t) for t in (meta.get("disallowedTools") or [])]
    permission_mode = str(meta.get("permissionMode") or "plan").strip()

    return ParsedAsset(
        id=name,
        kind=AssetKind.AGENT,
        rel_path=f"preset://{name}",
        resolved_path=f"preset://{name}",
        metadata={
            "name": name,
            "description": description,
            "source": "preset",
        },
        description=description,
        tools=tools,
        allowed_tools=[t for t in tools if t in {"Read", "Glob", "Grep"}],
        disallowed_tools=disallowed,
        permission_mode=permission_mode,
        char_count=len(clean_body),
        body=clean_body,
        blob_hash=compute_git_blob_sha1(clean_body.encode("utf-8")),
        git_state=GitVerifyState.CLEAN,
    )


def _load_all_preset_agents() -> dict[str, ParsedAsset]:
    return {agent_id: _load_preset_agent_from_md(agent_id) for agent_id in _PRESET_AGENT_ORDER}


PRESET_AGENTS: dict[str, ParsedAsset] = _load_all_preset_agents()


def get_preset_agent(agent_id: str) -> ParsedAsset:
    """按 ID 获取内置预设子代理的深拷贝。"""
    if agent_id not in PRESET_AGENTS:
        raise KeyError(f"未知的内置预设子代理: {agent_id}")
    return PRESET_AGENTS[agent_id].model_copy(deep=True)


def list_preset_agents() -> list[ParsedAsset]:
    """返回全部 7 个内置预设子代理。"""
    return [agent.model_copy(deep=True) for agent in PRESET_AGENTS.values()]


def default_4_stage_template() -> list[StageDefinition]:
    """默认 4 阶段工作流模板：需求 → 方案 → 实现 → 验收。"""
    return [
        StageDefinition(
            id="req",
            name="需求对齐",
            mode=StageMode.INTERACTIVE_READONLY,
            agent_source="preset",
            agent_id="req-analyst",
            allow_skip=False,
            tools=["Read", "Glob", "Grep"],
            allowed_tools=["Read", "Glob", "Grep"],
            disallowed_tools=["Write", "Edit", "MultiEdit", "Bash"],
            permission_mode="plan",
            max_turns=60,
        ),
        StageDefinition(
            id="plan",
            name="方案设计",
            mode=StageMode.INTERACTIVE_READONLY,
            agent_source="preset",
            agent_id="architect",
            allow_skip=False,
            tools=["Read", "Glob", "Grep"],
            allowed_tools=["Read", "Glob", "Grep"],
            disallowed_tools=["Write", "Edit", "MultiEdit", "Bash"],
            permission_mode="plan",
            max_turns=60,
        ),
        StageDefinition(
            id="implement",
            name="自主实现",
            mode=StageMode.AUTONOMOUS_WRITE,
            agent_source="preset",
            agent_id="implementer",
            allow_skip=False,
            tools=["Read", "Edit", "Write", "Glob", "Grep"],
            allowed_tools=["Read", "Glob", "Grep"],
            disallowed_tools=[],
            permission_mode="default",
            max_turns=120,
        ),
        StageDefinition(
            id="verify",
            name="自动验收",
            mode=StageMode.GATE_VERIFY,
            agent_source="preset",
            agent_id="verifier",
            allow_skip=False,
            tools=["Read", "Glob", "Grep", "Bash"],
            allowed_tools=["Read", "Glob", "Grep"],
            disallowed_tools=["Write", "Edit", "MultiEdit"],
            permission_mode="default",
            max_turns=40,
        ),
    ]


def get_stage_template(template_name: str = "default_4") -> list[StageDefinition]:
    """按模板名称返回阶段定义列表（仅保留 default_4 模板）。"""
    if template_name in {"default_4", "default"}:
        return default_4_stage_template()
    raise ValueError(f"未知的工作流模板: {template_name}（仅支持 default_4）")
