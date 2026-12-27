"""前置确定性上下文压缩器（ContextProducer）：复用 NetworkX Personalized PageRank + 二分预算裁剪。

设计借鉴 Aider `repomap.py`（Apache-2.0），但底层事实源来自已验证的 `jdt.ls` L0 符号与引用边，
严格保证注入 Prompt 的 L1 摘要不超过字符预算上限，对抗 Context Rot。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import networkx as nx
from networkx.algorithms.link_analysis.pagerank_alg import _pagerank_python
from pydantic import BaseModel, Field

from autodeme.semantic.analyzer import AnalyzedFile, ModuleAnalysisReport


class ContextDigest(BaseModel):
    """L1 精简上下文摘要产物（严格受 max_chars 硬上限约束）。"""

    kind: str
    summary_md: str
    full_artifact_path: str | None = None
    selected_files: list[str] = Field(default_factory=list)
    total_files: int = 0
    char_count: int = 0
    truncated: bool = False


def _format_file_line(af: AnalyzedFile, score: float) -> str:
    type_str = ", ".join(af.types[:3]) or Path(af.rel_path).stem
    methods = ", ".join(f"`{m.name}`(L{m.line})" for m in af.methods[:5])
    if len(af.methods) > 5:
        methods += f" …(+{len(af.methods) - 5})"
    suffix = f"：{methods}" if methods else ""
    return f"- [{score:.3f}] `{af.layer}` **{type_str}** (`{af.rel_path}`){suffix}"


def _matches_focus(rel_path: str, focus_paths: list[str]) -> bool:
    norm = rel_path.replace("\\", "/").lower()
    for raw in focus_paths:
        f = raw.strip().replace("\\", "/").lower().lstrip("./")
        if not f:
            continue
        if f in norm or norm.endswith(f) or Path(norm).name == Path(f).name:
            return True
    return False


def rank_files_with_pagerank(
    report: ModuleAnalysisReport,
    focus_paths: list[str] | None = None,
) -> list[tuple[AnalyzedFile, float]]:
    """使用 networkx.pagerank（Personalized PageRank）按 focus_paths 对文件排序。"""
    file_map = {af.rel_path: af for af in report.files if not af.error}
    if not file_map:
        return []

    graph = nx.DiGraph()
    for rel in file_map:
        graph.add_node(rel)
    for edge in report.file_edges:
        if edge.source_file in file_map and edge.target_file in file_map:
            graph.add_edge(edge.source_file, edge.target_file, weight=float(edge.weight))

    personalization: dict[str, float] | None = None
    cleaned_focus = [p for p in (focus_paths or []) if p and p.strip()]
    if cleaned_focus:
        weights: dict[str, float] = {}
        matched_any = False
        for rel in file_map:
            if _matches_focus(rel, cleaned_focus):
                weights[rel] = 10.0
                matched_any = True
            else:
                weights[rel] = 0.05
        if matched_any:
            personalization = weights

    # 使用 networkx 纯 Python 实现，避免隐式依赖 numpy/scipy（零额外编译依赖）
    scores = _pagerank_python(
        graph,
        alpha=0.85,
        personalization=personalization,
        weight="weight",
        max_iter=100,
    )

    # 按最大值归一化至 [0, 1]，让焦点文件与真实依赖邻居的分值差清晰可见
    max_score = max(scores.values(), default=0.0)
    if max_score > 0:
        norm_scores = {k: float(v) / max_score for k, v in scores.items()}
    else:
        norm_scores = {k: 0.0 for k in scores}

    # 保证直接命中 focus_paths 的文件始终排在最前面
    ranked = sorted(
        ((af, norm_scores.get(rel, 0.0)) for rel, af in file_map.items()),
        key=lambda item: (
            1 if (cleaned_focus and _matches_focus(item[0].rel_path, cleaned_focus)) else 0,
            item[1],
            len(item[0].methods),
        ),
        reverse=True,
    )
    return ranked


def build_ranked_digest(
    report: ModuleAnalysisReport,
    *,
    focus_paths: list[str] | None = None,
    max_chars: int = 6000,
    full_artifact_path: str | None = None,
) -> ContextDigest:
    """用 Personalized PageRank + 二分搜索预算裁剪，生成严格 <= max_chars 的 L1 简报。"""
    ranked = rank_files_with_pagerank(report, focus_paths=focus_paths)
    focus_note = ", ".join(focus_paths) if focus_paths else "（未指定，全局重要度排序）"

    header_lines = [
        f"### L1 结构切片：{report.target_subpath}（{report.analyzed_files} 文件）",
        f"- 聚焦路径：{focus_note}",
    ]
    if len(report.modules) > 1:
        top_mods = ", ".join(f"`{m.name}`({m.file_count})" for m in report.modules[:8])
        header_lines.append(f"- 子模块 Top：{top_mods}")
    if report.diagnostics:
        header_lines.append(f"- 编译诊断：{len(report.diagnostics)} 条")
    if full_artifact_path:
        header_lines.append(f"- 完整 L0 报告路径（按需查阅，不自动内联）：`{full_artifact_path}`")
    header_lines.extend(["", "**核心文件（按 Personalized PageRank 排序）**："])

    def _render_k(k: int) -> str:
        body = [_format_file_line(af, score) for af, score in ranked[:k]]
        footer = (
            [f"- …（已裁剪 {len(ranked) - k} 个低权重文件，可用 LSP 工具按需下钻）"]
            if k < len(ranked)
            else []
        )
        return "\n".join([*header_lines, *body, *footer])

    # 二分搜索找到能装进 max_chars 的最大条目数 k（借鉴 Aider repomap）
    lo, hi, best_k = 0, len(ranked), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _render_k(mid)
        if len(candidate) <= max_chars:
            best_k = mid
            lo = mid + 1
        else:
            hi = mid - 1

    rendered = _render_k(best_k)
    if len(rendered) > max_chars:
        rendered = rendered[: max(0, max_chars - 3)] + "..."

    return ContextDigest(
        kind="lsp_ranked_digest",
        summary_md=rendered,
        full_artifact_path=full_artifact_path,
        selected_files=[af.rel_path for af, _ in ranked[:best_k]],
        total_files=report.total_files,
        char_count=len(rendered),
        truncated=best_k < len(ranked),
    )


def build_git_impact_digest(
    repo_root: str | Path,
    *,
    max_chars: int = 3000,
) -> ContextDigest:
    """生成轻量 Git 变更影响面摘要（`git diff --stat`），供评审/验收阶段使用。"""
    root = Path(repo_root).resolve(strict=False)
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "diff", "--stat"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        diff_stat = completed.stdout.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        diff_stat = f"（获取 git diff --stat 失败：{exc}）"

    text = "### Git 变更影响面摘要\n" + (diff_stat or "（当前工作区无未暂存变更）")
    truncated = len(text) > max_chars
    if truncated:
        text = text[: max(0, max_chars - 3)] + "..."
    return ContextDigest(
        kind="git_impact_digest",
        summary_md=text,
        char_count=len(text),
        truncated=truncated,
    )
