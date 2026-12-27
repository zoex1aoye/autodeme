"""确定性零 Token 模块结构分析器：基于 ReadOnlyLspClient 批量提取符号树、分层与依赖边。"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from pathlib import Path

from pydantic import BaseModel, Field

from autodeme.semantic.base import ReadOnlyLspClient
from autodeme.semantic.env_detect import probe_lsp_environment
from autodeme.semantic.providers import build_jdtls_spec
from autodeme.semantic.spec import LspConfig, SemanticDiagnostic, SemanticSymbol


class AnalyzedMethod(BaseModel):
    name: str
    kind: str
    line: int
    container: str | None = None


class AnalyzedFile(BaseModel):
    rel_path: str
    module: str = "root"
    package: str | None = None
    layer: str = "other"
    types: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    methods: list[AnalyzedMethod] = Field(default_factory=list)
    diagnostics_count: int = 0
    error: str | None = None


class AnalyzedDependencyEdge(BaseModel):
    source_layer: str
    target_layer: str
    count: int


class FileDependencyEdge(BaseModel):
    """文件级引用边（供 networkx Personalized PageRank 建图排序）。"""

    source_file: str
    target_file: str
    weight: int = 1


class ModuleSummary(BaseModel):
    """子模块级聚合摘要（解决大 Monorepo 报告过长问题）。"""

    name: str
    file_count: int = 0
    layers: dict[str, int] = Field(default_factory=dict)
    entry_types: list[str] = Field(default_factory=list)


class ModuleAnalysisReport(BaseModel):
    """零 Token 生成的模块结构图谱（可序列化为 JSON 或渲染为精简 Markdown/Mermaid）。"""

    workspace_root: str
    target_subpath: str
    server_id: str
    total_files: int = 0
    analyzed_files: int = 0
    failed_files: int = 0
    ready_before_query: bool = False
    layers: dict[str, int] = Field(default_factory=dict)
    modules: list[ModuleSummary] = Field(default_factory=list)
    module_edges: list[AnalyzedDependencyEdge] = Field(default_factory=list)
    files: list[AnalyzedFile] = Field(default_factory=list)
    edges: list[AnalyzedDependencyEdge] = Field(default_factory=list)
    file_edges: list[FileDependencyEdge] = Field(default_factory=list)
    diagnostics: list[SemanticDiagnostic] = Field(default_factory=list)


_LAYER_ORDER = (
    "controller",
    "web",
    "provider",
    "service",
    "approval",
    "callback",
    "gateway",
    "client",
    "resolver",
    "agent",
    "ai",
    "tools",
    "strategy",
    "sync",
    "cursor",
    "form",
    "support",
    "job",
    "util",
    "exception",
    "mapper",
    "entity",
    "dto",
    "vo",
    "enums",
    "config",
    "other",
)

_DIRECT_LAYER_SEGMENTS = (
    "controller",
    "web",
    "provider",
    "gateway",
    "client",
    "resolver",
    "callback",
    "approval",
    "agent",
    "ai",
    "tools",
    "strategy",
    "sync",
    "cursor",
    "form",
    "job",
    "util",
    "utils",
    "exception",
    "mapper",
    "entity",
    "model",
    "dto",
    "vo",
    "config",
)


def classify_java_layer(rel_path: str) -> str:
    parts = [p.lower() for p in Path(rel_path).parts]
    for seg in _DIRECT_LAYER_SEGMENTS:
        if seg in parts:
            if seg == "utils":
                return "util"
            if seg == "model":
                return "entity"
            return seg
    if "enums" in parts or "enum" in parts:
        return "enums"
    if "service" in parts:
        return "service"
    if "support" in parts or "admission" in parts or "auth" in parts or "open" in parts:
        return "support"
    return "other"


def infer_submodule_name(rel_path: str) -> str:
    """提取子模块名（例如 `services/order/...` -> `services/order`）。"""
    parts = Path(rel_path).parts
    if "src" in parts:
        src_idx = parts.index("src")
        if src_idx > 0:
            return "/".join(parts[:src_idx])
    if len(parts) >= 2:
        return parts[0]
    return "root"


def _summarize_symbols(
    rel_path: str,
    symbols: list[SemanticSymbol],
) -> AnalyzedFile:
    package_name: str | None = None
    types: list[str] = []
    fields: list[str] = []
    methods: list[AnalyzedMethod] = []

    for sym in symbols:
        kind = sym.kind.lower()
        if kind == "package" and package_name is None:
            package_name = sym.name
        elif kind in ("class", "interface", "enum", "record"):
            if sym.name not in types:
                types.append(sym.name)
        elif kind in ("field", "constant", "enummember"):
            fields.append(sym.name)
        elif kind in ("method", "constructor"):
            methods.append(
                AnalyzedMethod(
                    name=sym.name,
                    kind=kind,
                    line=sym.location.line,
                    container=sym.container_name,
                )
            )

    return AnalyzedFile(
        rel_path=rel_path,
        module=infer_submodule_name(rel_path),
        package=package_name,
        layer=classify_java_layer(rel_path),
        types=types,
        fields=fields,
        methods=methods,
    )


_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# 避免通用短类名/内部类（如 Status / Resolved / Result）产生全仓假引用边
_GENERIC_TYPE_NAMES: frozenset[str] = frozenset(
    {
        "status",
        "resolved",
        "result",
        "context",
        "scope",
        "builder",
        "error",
        "detail",
        "summary",
        "item",
        "items",
        "entry",
        "entries",
        "row",
        "rows",
        "node",
        "info",
        "config",
        "request",
        "response",
        "body",
        "params",
        "filter",
        "handler",
        "state",
        "type",
        "kind",
        "mode",
        "data",
        "meta",
        "page",
        "query",
        "event",
        "action",
        "record",
        "target",
        "source",
        "value",
        "group",
        "field",
        "option",
    }
)


def _infer_edges(
    files: list[AnalyzedFile],
) -> tuple[
    list[AnalyzedDependencyEdge],
    list[FileDependencyEdge],
    list[AnalyzedDependencyEdge],
]:
    """仅对顶层主类名（按标识符边界精确匹配）推导分层边、文件边与子模块边，消除内部类假噪音。"""
    type_to_files: dict[str, list[AnalyzedFile]] = defaultdict(list)
    for af in files:
        stem = Path(af.rel_path).stem
        primary_names = [t for t in af.types if t == stem] or (af.types[:1] if af.types else [])
        for t in primary_names:
            t_lower = t.lower()
            if len(t) >= 6 and t_lower not in _GENERIC_TYPE_NAMES:
                type_to_files[t_lower].append(af)

    layer_counts: dict[tuple[str, str], int] = defaultdict(int)
    file_counts: dict[tuple[str, str], int] = defaultdict(int)
    mod_counts: dict[tuple[str, str], int] = defaultdict(int)

    for af in files:
        idents: set[str] = set()
        for f in af.fields:
            idents.update(tok.lower() for tok in _IDENT_RE.findall(f))
        for m in af.methods:
            idents.update(tok.lower() for tok in _IDENT_RE.findall(m.name))
        if not idents:
            continue

        seen_layers: set[str] = set()
        seen_mods: set[str] = set()
        for ident in idents:
            targets = type_to_files.get(ident)
            if not targets:
                continue
            for tgt in targets:
                if tgt.rel_path == af.rel_path:
                    continue
                file_counts[(af.rel_path, tgt.rel_path)] += 1
                if tgt.layer != af.layer:
                    seen_layers.add(tgt.layer)
                if tgt.module != af.module:
                    seen_mods.add(tgt.module)
        for tgt_layer in seen_layers:
            layer_counts[(af.layer, tgt_layer)] += 1
        for tgt_mod in seen_mods:
            mod_counts[(af.module, tgt_mod)] += 1

    layer_edges = [
        AnalyzedDependencyEdge(source_layer=s, target_layer=t, count=c)
        for (s, t), c in sorted(layer_counts.items(), key=lambda x: (-x[1], x[0]))
    ]
    file_edges = [
        FileDependencyEdge(source_file=s, target_file=t, weight=c)
        for (s, t), c in sorted(file_counts.items(), key=lambda x: (-x[1], x[0]))
    ]
    module_edges = [
        AnalyzedDependencyEdge(source_layer=s, target_layer=t, count=c)
        for (s, t), c in sorted(mod_counts.items(), key=lambda x: (-x[1], x[0]))
    ]
    return layer_edges, file_edges, module_edges


def _build_module_summaries(files: list[AnalyzedFile]) -> list[ModuleSummary]:
    grouped: dict[str, list[AnalyzedFile]] = defaultdict(list)
    for af in files:
        grouped[af.module].append(af)
    summaries: list[ModuleSummary] = []
    for mod_name, items in sorted(grouped.items(), key=lambda x: (-len(x[1]), x[0])):
        layer_map: dict[str, int] = defaultdict(int)
        entries: list[str] = []
        for af in items:
            layer_map[af.layer] += 1
            if af.layer in ("controller", "provider", "web") and af.types:
                entries.append(af.types[0])
        summaries.append(
            ModuleSummary(
                name=mod_name,
                file_count=len(items),
                layers=dict(layer_map),
                entry_types=entries[:8],
            )
        )
    return summaries


def render_analysis_markdown(report: ModuleAnalysisReport) -> str:
    """将结构分析报告渲染为精简、可直接注入 Agent 的 Markdown + Mermaid 图。"""
    lines: list[str] = [
        f"# 模块结构分析：{report.target_subpath}",
        "",
        f"- 工作区：`{report.workspace_root}`",
        f"- 语言服务器：`{report.server_id}`（就绪等待：{report.ready_before_query}）",
        f"- 文件数：{report.analyzed_files}/{report.total_files} 成功，{report.failed_files} 失败",
        f"- 诊断条目：{len(report.diagnostics)}",
    ]

    if len(report.modules) > 1:
        lines.extend(
            [
                "",
                "## 子模块聚合概览",
                "",
                "| 子模块 | 文件数 | 代表入口 |",
                "| :--- | :---: | :--- |",
            ]
        )
        for mod in report.modules:
            entry_str = ", ".join(f"`{e}`" for e in mod.entry_types[:5]) or "—"
            lines.append(f"| `{mod.name}` | {mod.file_count} | {entry_str} |")

    if report.module_edges:
        lines.extend(["", "## 子模块依赖图（Top 30）", "", "```mermaid", "flowchart LR"])
        for edge in report.module_edges[:30]:
            s_id = edge.source_layer.replace("/", "_").replace("-", "_")
            t_id = edge.target_layer.replace("/", "_").replace("-", "_")
            lines.append(
                f'    {s_id}["{edge.source_layer}"] -->|{edge.count}| {t_id}["{edge.target_layer}"]'
            )
        lines.append("```")

    lines.extend(["", "## 分层统计", "", "| 分层 | 文件数 |", "| :--- | :---: |"])
    for layer in _LAYER_ORDER:
        if layer in report.layers:
            lines.append(f"| `{layer}` | {report.layers[layer]} |")

    if report.edges:
        lines.extend(["", "## 分层依赖图（Top 25）", "", "```mermaid", "flowchart LR"])
        for edge in report.edges[:25]:
            lines.append(
                f'    {edge.source_layer}["{edge.source_layer}"] '
                f"-->|{edge.count}| "
                f'{edge.target_layer}["{edge.target_layer}"]'
            )
        lines.append("```")

    lines.extend(["", "## 核心文件与方法清单"])
    grouped: dict[str, list[AnalyzedFile]] = defaultdict(list)
    for af in report.files:
        grouped[af.layer].append(af)

    for layer in _LAYER_ORDER:
        items = grouped.get(layer)
        if not items:
            continue
        lines.extend(["", f"### `{layer}` ({len(items)})"])
        for af in sorted(items, key=lambda x: x.rel_path):
            type_str = ", ".join(af.types) or Path(af.rel_path).stem
            if af.error:
                lines.append(f"- `{af.rel_path}` — 错误：{af.error}")
                continue
            method_preview = ", ".join(f"`{m.name}`(L{m.line})" for m in af.methods[:8])
            if len(af.methods) > 8:
                method_preview += f" …(+{len(af.methods) - 8})"
            suffix = f"：{method_preview}" if method_preview else ""
            lines.append(f"- **{type_str}** (`{af.rel_path}`){suffix}")

    if report.diagnostics:
        lines.extend(["", "## 诊断摘要（前 30 条）"])
        for diag in report.diagnostics[:30]:
            lines.append(
                f"- [{diag.severity}] `{Path(diag.file_path).name}`:L{diag.line} — {diag.message}"
            )

    return "\n".join(lines) + "\n"


async def analyze_java_module_with_client(
    client: ReadOnlyLspClient,
    workspace_root: Path,
    target_dir: Path,
    *,
    max_files: int = 200,
    ready_timeout: float = 60.0,
) -> ModuleAnalysisReport:
    """使用给定 LSP 客户端批量分析目标目录下的 Java 文件（零 LLM Token）。"""
    ws = workspace_root.resolve(strict=False)
    target = target_dir.resolve(strict=False)
    java_files = sorted(
        p for p in target.rglob("*.java") if "src/test" not in str(p).replace("\\", "/")
    )[:max_files]

    try:
        rel_subpath = str(target.relative_to(ws))
    except ValueError:
        rel_subpath = str(target)

    await client.start()
    ready = await client.wait_ready(timeout=ready_timeout)

    analyzed: list[AnalyzedFile] = []
    failed = 0
    for fpath in java_files:
        try:
            rel = str(fpath.relative_to(ws))
        except ValueError:
            rel = fpath.name
        sym_res = await client.find_symbol("", file_path=fpath)
        if not sym_res.ok:
            failed += 1
            analyzed.append(
                AnalyzedFile(
                    rel_path=rel,
                    module=infer_submodule_name(rel),
                    layer=classify_java_layer(rel),
                    error=sym_res.error,
                )
            )
            continue
        analyzed.append(_summarize_symbols(rel, sym_res.symbols))

    diag_res = await client.diagnostics()
    diagnostics = diag_res.diagnostics if diag_res.ok else []

    layers: dict[str, int] = defaultdict(int)
    for af in analyzed:
        layers[af.layer] += 1

    layer_edges, file_edges, module_edges = _infer_edges(analyzed)
    return ModuleAnalysisReport(
        workspace_root=str(ws),
        target_subpath=rel_subpath,
        server_id=client.spec.server_id,
        total_files=len(java_files),
        analyzed_files=len(java_files) - failed,
        failed_files=failed,
        ready_before_query=ready,
        layers=dict(layers),
        modules=_build_module_summaries(analyzed),
        module_edges=module_edges,
        files=analyzed,
        edges=layer_edges,
        file_edges=file_edges,
        diagnostics=diagnostics,
    )


async def analyze_java_module(
    project_root: str | Path,
    target_subpath: str,
    *,
    config: LspConfig | None = None,
    max_files: int = 200,
    ready_timeout: float = 60.0,
) -> ModuleAnalysisReport:
    """对外入口：自动定位 Java 工作区（含 Monorepo `backend/`）并执行只读 jdt.ls 批量分析。"""
    root = Path(project_root).resolve(strict=False)
    target = (root / target_subpath).resolve(strict=False)
    ws = root
    for candidate in (target, *target.parents):
        if (candidate / "pom.xml").is_file() or (candidate / "build.gradle").is_file():
            ws = candidate
        if candidate == root:
            break

    cfg = config or LspConfig(enabled=True, timeout_seconds=90.0)
    probe = probe_lsp_environment(ws, cfg, run_version=False)
    spec, warns = build_jdtls_spec(ws, cfg, probe)
    if spec is None:
        raise RuntimeError(f"无法启动 jdt.ls: {'; '.join(warns)}")

    client = ReadOnlyLspClient(spec, ws, timeout_seconds=cfg.timeout_seconds)
    try:
        return await analyze_java_module_with_client(
            client,
            ws,
            target,
            max_files=max_files,
            ready_timeout=ready_timeout,
        )
    finally:
        await asyncio.shield(client.stop())
