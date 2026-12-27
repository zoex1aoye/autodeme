"""UI 表现层轻量视图状态与展示映射辅助函数（不含任何业务逻辑或账本写入）。"""

from __future__ import annotations

from dataclasses import dataclass, field

from autodeme.assets.presets import PRESET_AGENTS
from autodeme.models import (
    AssetGitReport,
    AssetKind,
    GitVerifyState,
    LoadStrategy,
    StageDefinition,
    StageMode,
    TaskStatus,
)


def get_stage_agent_display_name(stage: StageDefinition) -> str:
    """返回阶段子代理的中文显示名称，未配置时回退至 agent_id。"""
    if stage.agent_source == "preset" and stage.agent_id in PRESET_AGENTS:
        desc = (PRESET_AGENTS[stage.agent_id].description or "").strip()
        if "：" in desc:
            return desc.split("：", 1)[0].strip()
        if ":" in desc:
            return desc.split(":", 1)[0].strip()
        if desc:
            return desc
    return stage.agent_id


TASK_STATUS_META: dict[TaskStatus, tuple[str, str]] = {
    TaskStatus.QUEUED: ("排队中", "grey-7"),
    TaskStatus.PLANNING: ("对话对齐", "primary"),
    TaskStatus.AWAITING_APPROVAL: ("待人工确认", "amber-8"),
    TaskStatus.FROZEN: ("已冻结", "indigo-7"),
    TaskStatus.IMPLEMENTING: ("自主实施中", "deep-purple-6"),
    TaskStatus.VERIFYING: ("闸门验收中", "cyan-8"),
    TaskStatus.PAUSED: ("已暂停", "amber-8"),
    TaskStatus.CANCELLED: ("已终止", "grey-7"),
    TaskStatus.DONE: ("已完成", "positive"),
    TaskStatus.WAITING_INPUT: ("等待补充输入", "orange-8"),
    TaskStatus.BLOCKED: ("已阻断", "negative"),
    TaskStatus.FAILED: ("执行失败", "negative"),
}

RECEIPT_KIND_META: dict[str, tuple[str, str]] = {
    "stage": ("stage", "blue-grey-6"),
    "patch": ("patch", "deep-purple-5"),
    "gate": ("gate", "cyan-8"),
    "pause": ("pause", "amber-8"),
    "cancel": ("cancel", "grey-7"),
    "rewind": ("rewind", "orange-8"),
    "git": ("git", "teal-7"),
}

STAGE_MODE_LABELS: dict[StageMode, str] = {
    StageMode.INTERACTIVE_READONLY: "对话对齐（只读）",
    StageMode.AUTONOMOUS_WRITE: "自主实施（可写）",
    StageMode.GATE_VERIFY: "自动验收闸门",
    StageMode.GIT_ACTION: "人工授权 Git 提交",
}

STAGE_MODE_DEFAULT_TOOLS: dict[StageMode, tuple[list[str], list[str], list[str], str]] = {
    StageMode.INTERACTIVE_READONLY: (
        ["Read", "Glob", "Grep"],
        ["Read", "Glob", "Grep"],
        ["Write", "Edit", "MultiEdit", "Bash"],
        "plan",
    ),
    StageMode.AUTONOMOUS_WRITE: (
        ["Read", "Edit", "Write", "Glob", "Grep"],
        ["Read", "Glob", "Grep"],
        [],
        "default",
    ),
    StageMode.GATE_VERIFY: (
        ["Read", "Glob", "Grep", "Bash"],
        ["Read", "Glob", "Grep"],
        ["Write", "Edit", "MultiEdit"],
        "default",
    ),
    StageMode.GIT_ACTION: (
        ["Read", "Glob", "Grep"],
        ["Read", "Glob", "Grep"],
        ["Write", "Edit", "MultiEdit", "Bash"],
        "plan",
    ),
}

GIT_STATE_META: dict[GitVerifyState, tuple[str, str]] = {
    GitVerifyState.CLEAN: ("Clean", "positive"),
    GitVerifyState.DIRTY: ("Dirty", "warning"),
    GitVerifyState.COMMITTED_AHEAD: ("Ahead", "info"),
    GitVerifyState.UNTRACKED: ("Untracked", "orange-7"),
    GitVerifyState.BROKEN_LINK: ("Broken", "negative"),
    GitVerifyState.OUT_OF_BOUNDS: ("Out of Bounds", "negative"),
    GitVerifyState.NOT_A_GIT_REPO: ("非Git", "blue-grey-6"),
}

ASSET_KIND_LABELS: dict[AssetKind, str] = {
    AssetKind.RULE: "Rule 规约",
    AssetKind.SKILL: "Skill 技能",
    AssetKind.AGENT: "Agent 子代理",
    AssetKind.TEMPLATE: "Template 模板",
}

LOAD_STRATEGY_LABELS: dict[LoadStrategy, str] = {
    LoadStrategy.AUTO: "自动渐进（auto）",
    LoadStrategy.INLINE: "强制内联（inline）",
    LoadStrategy.INDEX_ONLY: "仅索引按需读（index_only）",
}


def summarize_asset_reports(reports: list[AssetGitReport] | None) -> tuple[str, str]:
    """根据项目资产核验报告生成侧边栏摘要文本与颜色。"""
    if reports is None:
        return ("未核验", "grey-6")
    if not reports:
        return ("无资产", "grey-6")

    broken = sum(
        1 for r in reports if r.state in {GitVerifyState.BROKEN_LINK, GitVerifyState.OUT_OF_BOUNDS}
    )
    if broken:
        return (f"{broken} 处异常", "negative")

    changed = sum(
        1
        for r in reports
        if r.state
        in {
            GitVerifyState.DIRTY,
            GitVerifyState.COMMITTED_AHEAD,
            GitVerifyState.UNTRACKED,
        }
    )
    if changed:
        return (f"{changed} 处变更", "warning")

    return ("Clean", "positive")


def split_paths_text(raw: str) -> list[str]:
    """将用户输入的逗号/换行分隔路径解析为去重有序列表。"""
    items: list[str] = []
    for chunk in raw.replace("\n", ",").split(","):
        cleaned = chunk.strip()
        if cleaned and cleaned not in items:
            items.append(cleaned)
    return items


@dataclass
class WorkbenchState:
    """当前浏览器客户端的纯视图状态（不持久化业务状态）。"""

    selected_project_id: str | None = None
    selected_task_id: str | None = None
    asset_reports: dict[str, list[AssetGitReport]] = field(default_factory=dict)
    busy_task_ids: set[str] = field(default_factory=set)
    details_drawer_open: bool = False
    viewed_stage_by_task: dict[str, str] = field(default_factory=dict)
