"""Git 分支命名与 Commit 规范渲染及元数据 JSON 安全解析工具。"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

DEFAULT_BRANCH_TEMPLATE = "{type}/{month}/{slug}"
DEFAULT_COMMIT_TEMPLATE = "{type}({scope}): {subject}"


def sanitize_slug(raw: str, max_len: int = 36) -> str:
    """将输入清洗为合法的 Git 分支短标识：仅保留小写字母/数字/连字符，去重并兜底 task。"""
    text = (raw or "").strip().lower()
    # 将空白、下划线、斜杠等分隔符统一转换为连字符
    text = re.sub(r"[\s_/]+", "-", text)
    # 仅保留小写字母、数字和连字符
    text = re.sub(r"[^a-z0-9-]", "", text)
    # 去重连续连字符并去除首尾连字符
    text = re.sub(r"-{2,}", "-", text).strip("-")
    if max_len > 0 and len(text) > max_len:
        text = text[:max_len].strip("-")
    return text or "task"


def _sanitize_ref_token(raw: str, fallback: str = "") -> str:
    text = (raw or "").strip().lower()
    text = re.sub(r"[^a-z0-9._-]", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-.")
    return text or fallback


def render_branch_name(
    template: str = DEFAULT_BRANCH_TEMPLATE,
    *,
    change_type: str = "feat",
    slug: str = "task",
    ticket: str = "",
    task_id: str = "",
    now: datetime | None = None,
) -> str:
    """按模板渲染合法 Git 分支名（默认 `{type}/{month}/{slug}`，month 为两位 MM）。"""
    tpl = (template or "").strip() or DEFAULT_BRANCH_TEMPLATE
    dt = now or datetime.now(UTC)
    safe_type = _sanitize_ref_token(change_type, fallback="feat").replace(".", "-")
    safe_slug = sanitize_slug(slug)
    safe_ticket = _sanitize_ref_token(ticket, fallback="")
    safe_task_id = _sanitize_ref_token(task_id, fallback="")

    replacements = {
        "{type}": safe_type,
        "{month}": dt.strftime("%m"),
        "{yyyymm}": dt.strftime("%Y%m"),
        "{date}": dt.strftime("%Y%m%d"),
        "{slug}": safe_slug,
        "{ticket}": safe_ticket,
        "{task_id}": safe_task_id,
    }
    rendered = tpl
    for token, value in replacements.items():
        rendered = rendered.replace(token, value)

    # 清理非法 Git ref 字符
    rendered = rendered.replace("@{", "")
    rendered = re.sub(r"[\s~^:?*\[\\\]]+", "-", rendered)
    rendered = rendered.replace("..", ".")
    # 清理因空可选占位符产生的多余分隔符
    rendered = re.sub(r"/{2,}", "/", rendered)
    segments: list[str] = []
    for seg in rendered.split("/"):
        cleaned = re.sub(r"-{2,}", "-", seg).strip("-.")
        if cleaned.endswith(".lock"):
            cleaned = cleaned[: -len(".lock")].strip("-.")
        if cleaned:
            segments.append(cleaned)
    final = "/".join(segments)
    return final or f"{safe_type}/{safe_slug}"


def summarize_changed_files(
    files: list[str],
    *,
    flat_limit: int = 5,
    max_groups: int = 5,
) -> str:
    """按数量自适应汇总涉及文件：1~5 个直接列出；≥6 个按前 2 层目录聚合统计。"""
    cleaned = [f.strip().replace("\\", "/") for f in files if f and f.strip()]
    if not cleaned:
        return ""
    # 去重并保持顺序
    unique: list[str] = list(dict.fromkeys(cleaned))
    count = len(unique)
    if count <= flat_limit:
        return f"涉及文件：{count} 个（{', '.join(unique)}）"

    groups: dict[str, int] = {}
    for rel in unique:
        parts = [p for p in rel.split("/") if p]
        if len(parts) >= 3:
            key = f"{parts[0]}/{parts[1]}/"
        elif len(parts) == 2:
            key = f"{parts[0]}/"
        else:
            key = "根目录"
        groups[key] = groups.get(key, 0) + 1

    ranked = sorted(groups.items(), key=lambda kv: (-kv[1], kv[0]))
    lines = [f"涉及文件：{count} 个"]
    if len(ranked) <= max_groups:
        for grp, cnt in ranked:
            lines.append(f"- {grp}: {cnt} 个")
    else:
        for grp, cnt in ranked[: max_groups - 1]:
            lines.append(f"- {grp}: {cnt} 个")
        rest = sum(cnt for _, cnt in ranked[max_groups - 1 :])
        lines.append(f"- 其他目录: {rest} 个")
    return "\n".join(lines)


def build_commit_body_draft(
    *,
    summary: str = "",
    files: list[str] | None = None,
    gate_status: str = "",
    max_summary_lines: int = 3,
) -> str:
    """确定性生成结构化 Commit Body 预填草稿（零 LLM token）。"""
    sections: list[str] = []
    bullet_lines: list[str] = []
    for raw in (summary or "").splitlines():
        line = re.sub(r"^[#>*`\-\s]+", "", raw).strip()
        if not line:
            continue
        if len(line) > 100:
            line = line[:97].rstrip() + "..."
        bullet_lines.append(f"- {line}")
        if len(bullet_lines) >= max_summary_lines:
            break
    if bullet_lines:
        sections.append("变更摘要：\n" + "\n".join(bullet_lines))

    file_block = summarize_changed_files(list(files or []))
    if file_block:
        sections.append(file_block)

    if gate_status.strip():
        sections.append(f"验收状态：{gate_status.strip()}")

    return "\n\n".join(sections)


def render_commit_message(
    template: str,
    *,
    change_type: str = "feat",
    scope: str = "",
    subject: str = "更新",
    ticket: str = "",
    body: str = "",
) -> str:
    """按模板渲染 Commit Message；scope/ticket 为空自动去括号，body 非空时追加正文。"""
    tpl = (template or "").strip() or DEFAULT_COMMIT_TEMPLATE
    safe_type = _sanitize_ref_token(change_type, fallback="feat").replace(".", "-")
    safe_scope = (scope or "").strip()
    safe_subject = (subject or "").strip() or "更新"
    safe_ticket = (ticket or "").strip()
    safe_body = (body or "").strip()

    has_ticket_slot = "{ticket}" in tpl
    rendered = tpl
    if not safe_scope:
        rendered = rendered.replace("({scope})", "").replace("[{scope}]", "").replace("{scope}", "")
    else:
        rendered = rendered.replace("{scope}", safe_scope)

    if not safe_ticket:
        rendered = (
            rendered.replace("({ticket})", "").replace("[{ticket}]", "").replace("{ticket}", "")
        )
    else:
        rendered = rendered.replace("{ticket}", safe_ticket)

    rendered = rendered.replace("{type}", safe_type).replace("{subject}", safe_subject)
    # 清理空括号、多余空白与异常冒号前空格
    rendered = re.sub(r"\(\s*\)|\[\s*\]", "", rendered)
    rendered = re.sub(r"\s+:", ":", rendered)
    rendered = re.sub(r"[ \t]{2,}", " ", rendered).strip()
    header = rendered or f"{safe_type}: {safe_subject}"
    if safe_ticket and not has_ticket_slot:
        header = f"{header} ({safe_ticket})"
    if safe_body:
        return f"{header}\n\n{safe_body}"
    return header


def _fallback_title(text: str) -> str:
    for raw_line in (text or "").splitlines():
        cleaned = re.sub(r"^[#>*`\-\s]+", "", raw_line).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if not cleaned:
            continue
        cleaned = re.sub(
            r"^(?:请|帮我|麻烦)?(?:参照|参考|基于)(?:现有|已有|目前)?[^，,。；;]{1,20}[，,]\s*",
            "",
            cleaned,
        )
        first_clause = re.split(r"[。！？!?；;，,]", cleaned, maxsplit=1)[0].strip() or cleaned
        return first_clause[:18].rstrip("，,。、：；！？") or "新会话"
    return "新会话"


def _extract_json_object(raw_text: str) -> dict[str, object] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    # 优先提取 markdown code fence 中的 JSON
    fence_match = re.search(
        r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE
    )
    candidate = fence_match.group(1) if fence_match else text
    if not candidate.startswith("{"):
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        candidate = candidate[start : end + 1]
    try:
        parsed = json.loads(candidate)
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_metadata_response(
    raw_text: str,
    *,
    allowed_types: list[str],
    fallback_text: str,
) -> tuple[str, str, str, str]:
    """解析元信息 JSON（兼容 markdown code fence），返回 (title, change_type, scope, slug)。"""
    norm_allowed = [t.strip().lower() for t in allowed_types if t.strip()]
    allowed_set = set(norm_allowed)
    fallback_type = "feat" if ("feat" in allowed_set or not norm_allowed) else norm_allowed[0]
    fallback_title = _fallback_title(fallback_text)
    fallback_slug = sanitize_slug(fallback_text)

    data = _extract_json_object(raw_text)
    if data is None:
        return fallback_title, fallback_type, "", fallback_slug

    # title
    raw_title = str(data.get("title") or "").strip()
    cleaned_title = raw_title.strip(" \t\"'“”‘’《》【】[]「」`。.!！?？")
    cleaned_title = re.sub(r"\s+", " ", cleaned_title)
    final_title = cleaned_title if 2 <= len(cleaned_title) <= 24 else fallback_title

    # type（兼容 type / change_type 键名）
    raw_type = str(data.get("type") or data.get("change_type") or "").strip().lower()
    if raw_type and (not allowed_set or raw_type in allowed_set):
        final_type = raw_type
    else:
        final_type = fallback_type

    # scope
    raw_scope = str(data.get("scope") or "").strip()
    cleaned_scope = re.sub(r"[^a-zA-Z0-9._-]", "", raw_scope)[:24].strip("-.")
    final_scope = cleaned_scope

    # slug
    raw_slug = str(data.get("slug") or "").strip()
    final_slug = sanitize_slug(raw_slug) if raw_slug else fallback_slug

    return final_title, final_type, final_scope, final_slug
