"""阶段 1 ContextProducer 测试：NetworkX Personalized PageRank、二分预算裁剪与编译器集成。"""

from __future__ import annotations

from pathlib import Path

from autodeme.assets.presets import get_preset_agent
from autodeme.compiler.compiler import NodeCompiler
from autodeme.models import FrozenSnapshot, NodeSpec, PlanIR
from autodeme.semantic.analyzer import (
    AnalyzedFile,
    AnalyzedMethod,
    FileDependencyEdge,
    ModuleAnalysisReport,
    ModuleSummary,
    classify_java_layer,
    infer_submodule_name,
)
from autodeme.semantic.context_producer import (
    build_git_impact_digest,
    build_ranked_digest,
    rank_files_with_pagerank,
)


def _sample_report(file_count: int = 25) -> ModuleAnalysisReport:
    files: list[AnalyzedFile] = [
        AnalyzedFile(
            rel_path="services/mod-core/src/main/java/com/demo/external/mapper/LegacySyncMapper.java",
            module="services/mod-core",
            layer=classify_java_layer(
                "services/mod-core/src/main/java/com/demo/external/mapper/LegacySyncMapper.java"
            ),
            types=["LegacySyncMapper"],
            methods=[AnalyzedMethod(name="selectChance", kind="method", line=12)],
        ),
        AnalyzedFile(
            rel_path="services/mod-core/src/main/java/com/demo/sync/LegacySyncService.java",
            module="services/mod-core",
            layer=classify_java_layer(
                "services/mod-core/src/main/java/com/demo/sync/LegacySyncService.java"
            ),
            types=["LegacySyncService"],
            fields=["legacySyncMapper"],
            methods=[AnalyzedMethod(name="syncAll", kind="method", line=25)],
        ),
    ]
    for i in range(file_count):
        rel = f"services/mod-other/src/main/java/com/demo/tools/HelperTool{i}.java"
        files.append(
            AnalyzedFile(
                rel_path=rel,
                module=infer_submodule_name(rel),
                layer=classify_java_layer(rel),
                types=[f"HelperTool{i}"],
                methods=[AnalyzedMethod(name=f"execute{i}(String arg)", kind="method", line=10)],
            )
        )
    edges = [
        FileDependencyEdge(
            source_file=files[1].rel_path,
            target_file=files[0].rel_path,
            weight=5,
        )
    ]
    return ModuleAnalysisReport(
        workspace_root="/tmp/backend",
        target_subpath=".",
        server_id="jdtls",
        total_files=len(files),
        analyzed_files=len(files),
        modules=[
            ModuleSummary(name="services/mod-core", file_count=2),
            ModuleSummary(name="services/mod-other", file_count=file_count),
        ],
        files=files,
        file_edges=edges,
    )


def test_classify_layer_and_submodule_refinements() -> None:
    assert classify_java_layer("services/mod-ops/src/main/java/com/x/tools/Foo.java") == "tools"
    assert (
        classify_java_layer("services/mod-core/src/main/java/com/x/callback/Bar.java") == "callback"
    )
    assert classify_java_layer("services/mod-core/src/main/java/com/x/sync/Baz.java") == "sync"
    assert classify_java_layer("services/mod-agent/src/main/java/com/x/agent/Qux.java") == "agent"
    assert infer_submodule_name("services/mod-a/src/main/java/com/x/A.java") == "services/mod-a"


def test_pagerank_focus_and_binary_search_budget() -> None:
    report = _sample_report(file_count=30)
    ranked = rank_files_with_pagerank(report, focus_paths=["LegacySyncService.java"])
    # 焦点文件权重为 1.0；其直接依赖目标 LegacySyncMapper 得分必须显著高于无关 HelperTool
    assert ranked[0][0].types == ["LegacySyncService"]
    assert ranked[0][1] == 1.0
    score_by_type = {af.types[0]: sc for af, sc in ranked}
    assert score_by_type["LegacySyncMapper"] > score_by_type["HelperTool0"]

    digest = build_ranked_digest(
        report,
        focus_paths=["LegacySyncMapper.java"],
        max_chars=900,
        full_artifact_path=".autodeme/analysis/backend.json",
    )
    assert digest.char_count <= 900
    assert len(digest.summary_md) <= 900
    assert digest.truncated is True
    assert "LegacySyncMapper" in digest.summary_md
    assert ".autodeme/analysis/backend.json" in digest.summary_md


def test_compiler_injects_l1_digest_with_hard_cap_and_legacy_compat(tmp_path: Path) -> None:
    legacy_snap_json = """
    {
        "schema_version": "2.0",
        "project_root": "/tmp/legacy",
        "plan": {"task_id": "t1", "title": "Legacy", "requirement": "req"}
    }
    """
    legacy = FrozenSnapshot.model_validate_json(legacy_snap_json)
    assert legacy.pre_context_digest == ""

    ws = tmp_path / "repo"
    ws.mkdir()
    agent = get_preset_agent("req-analyst")
    node = NodeSpec(
        id="req",
        role="需求",
        agent_asset_id=agent.id,
        tools=["Read"],
        allowed_tools=["Read"],
        allowed_write_paths=[],
    )
    huge_digest = "A" * 10000
    snap = FrozenSnapshot(
        project_root=str(ws),
        execution_cwd=str(ws),
        plan=PlanIR(task_id="t2", title="Digest", requirement="梳理拆分"),
        assets={agent.id: agent},
        nodes={node.id: node},
        pre_context_digest=huge_digest,
    )
    req = NodeCompiler().compile(snap, node.id, task_prompt="分析模块")
    assert "## 项目结构精简摘要（L1 切片，确定性预分析）" in req.system_prompt
    assert "A" * 9000 not in req.system_prompt


def test_git_impact_digest_on_temp_dir(tmp_path: Path) -> None:
    digest = build_git_impact_digest(tmp_path, max_chars=200)
    assert digest.char_count <= 200
    assert "Git 变更影响面摘要" in digest.summary_md


def test_infer_edges_ignores_generic_inner_class_noise() -> None:
    from autodeme.semantic.analyzer import _infer_edges

    noisy_resolver = AnalyzedFile(
        rel_path="services/mod-b/src/main/java/com/x/LeaderResolver.java",
        module="services/mod-b",
        layer="resolver",
        types=["LeaderResolver", "Status", "Resolved"],
        methods=[AnalyzedMethod(name="resolve(String)", kind="method", line=10)],
    )
    consumer = AnalyzedFile(
        rel_path="services/mod-a/src/main/java/com/x/BidService.java",
        module="services/mod-a",
        layer="service",
        types=["BidService"],
        fields=["status", "resolved", "leaderResolver"],
        methods=[AnalyzedMethod(name="check(Status, Resolved)", kind="method", line=20)],
    )
    _layer_edges, file_edges, _mod_edges = _infer_edges([noisy_resolver, consumer])
    # 仅主类名 `LeaderResolver`（精确标识符匹配）应建边；Status/Resolved 不产生额外重复权重
    assert len(file_edges) == 1
    assert file_edges[0].source_file == consumer.rel_path
    assert file_edges[0].target_file == noisy_resolver.rel_path
    assert file_edges[0].weight == 1
