"""阶段模板文件编排：为每个工作流阶段幂等生成可编辑 Markdown / PlanIR 模板并解析回执产物。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

_STAGE_FILENAME_MAP: dict[str, str] = {
    "req": "req.md",
    "plan": "design.md",
    "implement": "implement.md",
}

_PLAN_IR_LIST_KEYS: tuple[str, ...] = (
    "target_files",
    "forbidden_paths",
    "acceptance_commands",
    "required_symbols",
)
_PLAN_IR_ALLOWED_KEYS: frozenset[str] = frozenset({"summary", *_PLAN_IR_LIST_KEYS})

_STARTER_PLAN_IR: dict[str, Any] = {
    "summary": "",
    "target_files": [],
    "forbidden_paths": [],
    "acceptance_commands": [],
    "required_symbols": [],
}

_STARTER_TEMPLATES: dict[str, str] = {
    "req": (
        "# 需求对齐（req.md）\n"
        "\n"
        "<!-- 请直接编辑本文件记录需求分析结果，保留章节结构。 -->\n"
        "\n"
        "## 1. 背景与目标\n"
        "\n"
        "## 2. 功能范围与边界\n"
        "\n"
        "## 3. 验收标准\n"
        "\n"
        "## 4. 待确认问题\n"
    ),
    "plan": (
        "# 方案设计（design.md）\n"
        "\n"
        "<!-- 请直接编辑本文件输出技术方案，并同步填写同目录 plan_ir.json。 -->\n"
        "\n"
        "## 1. 方案概述\n"
        "\n"
        "## 2. 改动文件清单\n"
        "\n"
        "## 3. 禁止改动路径（forbidden_paths）\n"
        "\n"
        "## 4. 验收命令说明\n"
        "\n"
        "> 注意：所有 `acceptance_commands` 均以 **仓库根目录（repository root）** 作为 "
        "`cwd` 执行。\n"
        "> 例如：Maven 多模块项目必须显式传入 `-f backend/pom.xml`。\n"
        "\n"
        "## 5. 关键符号与接口签名（required_symbols）\n"
        "\n"
        "## 6. 风险与回滚策略\n"
    ),
    "implement": (
        "# 实现记录（implement.md）\n"
        "\n"
        "<!-- 请直接编辑本文件记录改动摘要与自测证据。 -->\n"
        "\n"
        "## 1. 已完成改动\n"
        "\n"
        "## 2. 偏离方案说明\n"
        "\n"
        "## 3. 自测与验证命令\n"
        "\n"
        "## 4. 未决项\n"
    ),
}

_GENERIC_TEMPLATE_BODY = (
    "<!-- 请直接编辑本文件记录当前阶段产物。 -->\n"
    "\n"
    "## 1. 阶段结论\n"
    "\n"
    "## 2. 产物与证据\n"
    "\n"
    "## 3. 未决项\n"
)


class StageTemplateBundle(BaseModel):
    """单个工作流阶段（特定修订号）的模板文件清单。"""

    stage_id: str
    revision: int
    stage_dir: str
    markdown_path: str
    plan_ir_path: str | None = None
    allowed_write_paths: list[str]


class ResolvedStageArtifact(BaseModel):
    """从阶段模板文件或回退文本中解析出的阶段产物。"""

    content_md: str
    plan_ir_updates: dict[str, Any] = Field(default_factory=dict)
    source: str
    plan_ir_error: str | None = None


def _starter_markdown(stage_id: str, stage_name: str = "", mode: str = "") -> str:
    """生成阶段初始 Markdown 模板文本。"""
    if stage_id in _STARTER_TEMPLATES:
        return _STARTER_TEMPLATES[stage_id]
    title = stage_name.strip() or stage_id
    mode_suffix = f"（{mode}）" if mode else ""
    return f"# {title}{mode_suffix}\n\n{_GENERIC_TEMPLATE_BODY}"


def _starter_plan_ir_text() -> str:
    """生成初始 plan_ir.json 文本。"""
    return json.dumps(_STARTER_PLAN_IR, ensure_ascii=False, indent=2) + "\n"


def _is_untouched_markdown(stage_id: str, text: str) -> bool:
    """判断 Markdown 文本是否仍为未修改的初始模板。"""
    normalized = text.strip()
    if not normalized:
        return True
    if stage_id in _STARTER_TEMPLATES:
        return normalized == _STARTER_TEMPLATES[stage_id].strip()
    lines = normalized.splitlines()
    if len(lines) >= 2 and lines[0].startswith("# "):
        body = "\n".join(lines[1:]).strip()
        return body == _GENERIC_TEMPLATE_BODY.strip()
    return normalized == _GENERIC_TEMPLATE_BODY.strip()


def _is_untouched_plan_ir(text: str) -> bool:
    """判断 plan_ir.json 是否仍为未修改的初始模板。"""
    stripped = text.strip()
    if not stripped:
        return True
    if stripped == _starter_plan_ir_text().strip():
        return True
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and parsed == _STARTER_PLAN_IR


def _normalize_plan_ir_dict(raw: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """校验并提取 PlanIR 允许的字段，非法结构返回显式错误信息。"""
    updates: dict[str, Any] = {}
    for key in sorted(_PLAN_IR_ALLOWED_KEYS):
        if key not in raw:
            continue
        value = raw[key]
        if key == "summary":
            if not isinstance(value, str):
                return (
                    {},
                    f"plan_ir.json 字段 `summary` 必须为字符串，实际为 {type(value).__name__}",
                )
            updates[key] = value.strip()
            continue
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return {}, f"plan_ir.json 字段 `{key}` 必须为字符串数组"
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            norm = item.strip()
            if norm and norm not in seen:
                seen.add(norm)
                cleaned.append(norm)
        updates[key] = cleaned
    return updates, None


def prepare_stage_templates(
    temp_dir: str | Path,
    stage_id: str,
    *,
    revision: int = 1,
    mode: str = "interactive_readonly",
    stage_name: str = "",
) -> StageTemplateBundle:
    """幂等准备 `<temp_dir>/stages/rev_<revision>/` 下的阶段模板文件，绝不覆盖已有编辑。"""
    stage_dir = (Path(temp_dir).resolve(strict=False) / "stages" / f"rev_{revision}").resolve(
        strict=False
    )
    stage_dir.mkdir(parents=True, exist_ok=True)

    filename = _STAGE_FILENAME_MAP.get(stage_id, f"{stage_id}.md")
    markdown_path = (stage_dir / filename).resolve(strict=False)
    if not markdown_path.exists():
        markdown_path.write_text(
            _starter_markdown(stage_id, stage_name=stage_name, mode=mode),
            encoding="utf-8",
        )

    allowed_write_paths = [str(markdown_path)]
    plan_ir_path_str: str | None = None
    if stage_id == "plan":
        plan_ir_path = (stage_dir / "plan_ir.json").resolve(strict=False)
        if not plan_ir_path.exists():
            plan_ir_path.write_text(_starter_plan_ir_text(), encoding="utf-8")
        plan_ir_path_str = str(plan_ir_path)
        allowed_write_paths.append(plan_ir_path_str)

    return StageTemplateBundle(
        stage_id=stage_id,
        revision=revision,
        stage_dir=str(stage_dir),
        markdown_path=str(markdown_path),
        plan_ir_path=plan_ir_path_str,
        allowed_write_paths=allowed_write_paths,
    )


def format_template_prompt_hint(bundle: StageTemplateBundle) -> str:
    """生成简短中文提示，引导模型使用 Write/Edit 精确写入持久阶段产物文件。"""
    paths = [bundle.markdown_path]
    if bundle.plan_ir_path:
        paths.append(bundle.plan_ir_path)
    bullet_lines = "\n".join(f"- `{p}`" for p in paths)
    extra = (
        "\n提示：请将机器契约（`summary` / `target_files` / `forbidden_paths` / "
        "`acceptance_commands` / `required_symbols`）直接写入 `plan_ir.json`；"
        "`acceptance_commands` 以仓库根目录为工作目录"
        "（例如 Maven 多模块需含 `-f backend/pom.xml`，"
        "且 `-pl` 使用 `{CHANGED_MODULES}` 或 `:artifactId` 前缀）。"
        if bundle.plan_ir_path
        else ""
    )
    return (
        "【阶段产物写入白名单（业务仓库严格只读）】\n"
        "编排器已为本阶段预置以下持久产物路径（位于用户账本目录，不污染业务仓库），"
        "并仅放行对这几个精确文件的 `Write` / `Edit`：\n"
        f"{bullet_lines}\n"
        "请直接将完整产物写入上述文件（严禁修改业务仓库任何文件），最终回复只需给出简明摘要。"
        f"{extra}"
    )


def resolve_stage_artifact(
    bundle: StageTemplateBundle,
    *,
    final_text: str,
    extract_fallback_plan_ir: Callable[[str], dict[str, Any]] | None = None,
) -> ResolvedStageArtifact:
    """优先从已编辑的阶段模板文件读取产物，未修改时回退到模型最终文本。"""
    fallback_text = final_text.strip()
    md_from_file = False
    content_md = fallback_text

    md_path = Path(bundle.markdown_path)
    if md_path.exists() and md_path.is_file():
        raw_md = md_path.read_text(encoding="utf-8")
        if not _is_untouched_markdown(bundle.stage_id, raw_md):
            content_md = raw_md.strip()
            md_from_file = True

    plan_ir_updates: dict[str, Any] = {}
    plan_ir_error: str | None = None
    plan_ir_from_file = False
    plan_ir_from_fallback = False

    if bundle.plan_ir_path:
        ir_path = Path(bundle.plan_ir_path)
        if ir_path.exists() and ir_path.is_file():
            raw_ir = ir_path.read_text(encoding="utf-8")
            if not _is_untouched_plan_ir(raw_ir):
                try:
                    parsed = json.loads(raw_ir)
                except json.JSONDecodeError as exc:
                    plan_ir_error = f"plan_ir.json 解析失败：{exc.msg}（第 {exc.lineno} 行）"
                else:
                    if not isinstance(parsed, dict):
                        plan_ir_error = (
                            f"plan_ir.json 顶层必须为 JSON 对象，实际为 {type(parsed).__name__}"
                        )
                    else:
                        normalized, norm_err = _normalize_plan_ir_dict(parsed)
                        if norm_err is not None:
                            plan_ir_error = norm_err
                        else:
                            plan_ir_updates = normalized
                            plan_ir_from_file = True

        if not plan_ir_from_file and plan_ir_error is None and extract_fallback_plan_ir:
            fallback_ir = extract_fallback_plan_ir(final_text)
            if isinstance(fallback_ir, dict):
                normalized_fb, _ = _normalize_plan_ir_dict(fallback_ir)
                if normalized_fb:
                    plan_ir_updates = normalized_fb
                    plan_ir_from_fallback = True

    if (md_from_file and plan_ir_from_fallback) or (not md_from_file and plan_ir_from_file):
        source = "mixed"
    elif md_from_file:
        source = "file"
    else:
        source = "fallback_text"

    return ResolvedStageArtifact(
        content_md=content_md,
        plan_ir_updates=plan_ir_updates,
        source=source,
        plan_ir_error=plan_ir_error,
    )
