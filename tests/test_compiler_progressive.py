"""测试：渐进式披露编译器（globs 剪枝、短内联/超长索引、Skill references）与 PathGuard。"""

from __future__ import annotations

from pathlib import Path

from autodeme.assets.resolver import AssetResolver, freeze_assets_to_dir
from autodeme.compiler.compiler import NodeCompiler, PathGuard
from autodeme.models import (
    AssetBinding,
    AssetKind,
    AssetLink,
    FrozenSnapshot,
    GitVerifyState,
    LoadStrategy,
    NodeSpec,
    ParsedAsset,
    PlanIR,
)


def test_path_guard_allows_snapshot_read_but_forbids_snapshot_write(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / "modules/coupon").mkdir(parents=True)
    (proj / "modules/refund").mkdir(parents=True)
    (proj / "core/auth").mkdir(parents=True)
    snap_dir = proj / ".autodeme/snapshots/sess-1/assets"
    snap_dir.mkdir(parents=True)
    snap_rule = snap_dir / "rule.md"
    snap_rule.write_text("# frozen rule", encoding="utf-8")

    outside = tmp_path / "outside.py"
    outside.write_text("# outside", encoding="utf-8")
    (proj / "modules/coupon/evil_link.py").symlink_to(outside)

    guard = PathGuard(
        proj,
        allowed_write_paths=["modules/coupon"],
        forbidden_paths=["core/auth", "modules/refund"],
        allowed_read_roots=[snap_dir],
    )

    # 读取冻结快照允许
    ok_read_snap, _ = guard.check_read(snap_rule)
    assert ok_read_snap is True

    # 读取项目外敏感文件禁止
    ok_read_outside, _ = guard.check_read(outside)
    assert ok_read_outside is False

    # 写入冻结快照目录严格禁止
    ok_write_snap, reason_snap = guard.check_write(snap_rule)
    assert ok_write_snap is False
    assert "只读快照" in reason_snap

    # 白名单写入允许
    ok_w, _ = guard.check_write("modules/coupon/service.py")
    assert ok_w is True

    # 禁改区/穿越/软链逃逸禁止
    ok_forbid, reason_forbid = guard.check_write("modules/refund/service.py")
    assert ok_forbid is False
    assert "禁改区" in reason_forbid
    assert guard.check_write("modules/coupon/../../core/auth/login.py")[0] is False
    assert guard.check_write("modules/coupon/evil_link.py")[0] is False


def test_progressive_disclosure_globs_pruning_budget_and_skill_references(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    (proj / ".codebuddy/rules").mkdir(parents=True)
    (proj / ".codebuddy/skills/clone/references").mkdir(parents=True)
    (proj / ".codebuddy/skills/clone/scripts").mkdir(parents=True)

    # 1. 短规约（匹配目标文件 -> 应内联）
    (proj / ".codebuddy/rules/coupon.md").write_text(
        "---\ndescription: 优惠券业务规约\nglobs:\n  - modules/coupon/**\n---\n\n"
        "SHORT_COUPON_RULE_BODY\n",
        encoding="utf-8",
    )
    # 2. 不匹配模块的规约（globs 指向 modules/auth/** -> 应被剪枝）
    (proj / ".codebuddy/rules/auth.md").write_text(
        "---\ndescription: 认证模块规约\nglobs:\n  - modules/auth/**\n---\n\nAUTH_ONLY_RULE_BODY\n",
        encoding="utf-8",
    )
    # 3. 超长全局规约（超过 inline_char_budget -> 应降级为紧凑索引）
    long_body = "LONG_RULE_SECRET_LINE\n" + ("X" * 450)
    (proj / ".codebuddy/rules/long.md").write_text(
        f"---\ndescription: 超长架构规范\n---\n\n{long_body}\n",
        encoding="utf-8",
    )
    # 4. alwaysApply: false 规约 -> AUTO 策略下应降级为索引
    (proj / ".codebuddy/rules/optional.md").write_text(
        "---\ndescription: 可选性能建议\nalwaysApply: false\n---\n\nOPTIONAL_PERF_BODY\n",
        encoding="utf-8",
    )
    # 5. Skill（含 references/ 与 scripts/ -> SKILL.md 内联，但 references/ 正文永不内联）
    (proj / ".codebuddy/skills/clone/SKILL.md").write_text(
        "---\nname: clone\ndescription: 照猫画虎填槽技能\nallowed-tools: Read, Edit\n---\n\n"
        "SKILL_MAIN_INSTRUCTIONS\n",
        encoding="utf-8",
    )
    (proj / ".codebuddy/skills/clone/references/big_ref.md").write_text(
        "NEVER_INLINE_REFERENCE_CONTENT\n",
        encoding="utf-8",
    )
    (proj / ".codebuddy/skills/clone/scripts/verify.py").write_text(
        "NEVER_INLINE_SCRIPT_CONTENT\n",
        encoding="utf-8",
    )

    resolver = AssetResolver(proj)
    links = [
        AssetLink(id="rule:coupon", kind=AssetKind.RULE, rel_path=".codebuddy/rules/coupon.md"),
        AssetLink(id="rule:auth", kind=AssetKind.RULE, rel_path=".codebuddy/rules/auth.md"),
        AssetLink(id="rule:long", kind=AssetKind.RULE, rel_path=".codebuddy/rules/long.md"),
        AssetLink(id="rule:optional", kind=AssetKind.RULE, rel_path=".codebuddy/rules/optional.md"),
        AssetLink(
            id="skill:clone", kind=AssetKind.SKILL, rel_path=".codebuddy/skills/clone/SKILL.md"
        ),
    ]
    parsed = {link.id: resolver.load_asset(link) for link in links}
    parsed["agent:impl"] = ParsedAsset(
        id="agent:impl",
        kind=AssetKind.AGENT,
        rel_path="preset://implementer",
        resolved_path="preset://implementer",
        body="你是实施代理。",
        blob_hash="preset",
        git_state=GitVerifyState.CLEAN,
    )

    snap_dir = proj / ".autodeme/snapshots/sess-p1/assets"
    freeze_assets_to_dir(proj, parsed, snap_dir)

    snapshot = FrozenSnapshot(
        project_root=str(proj.resolve()),
        execution_cwd=str(proj.resolve()),
        snapshot_assets_dir=str(snap_dir.resolve()),
        plan=PlanIR(
            requirement="新增优惠券服务",
            target_files=["modules/coupon/service.py"],
            forbidden_paths=["modules/refund"],
        ),
        assets=parsed,
        nodes={
            "implement": NodeSpec(
                id="implement",
                role="implementer",
                agent_asset_id="agent:impl",
                rule_bindings=[
                    AssetBinding(asset_id="rule:coupon", load_strategy=LoadStrategy.AUTO),
                    AssetBinding(asset_id="rule:auth", load_strategy=LoadStrategy.AUTO),
                    AssetBinding(asset_id="rule:long", load_strategy=LoadStrategy.AUTO),
                    AssetBinding(asset_id="rule:optional", load_strategy=LoadStrategy.AUTO),
                ],
                skill_bindings=[
                    AssetBinding(asset_id="skill:clone", load_strategy=LoadStrategy.AUTO),
                ],
                tools=["Read", "Edit"],
                allowed_tools=["Read"],
                allowed_write_paths=["modules/coupon"],
            )
        },
    )

    compiler = NodeCompiler(inline_char_budget=200, total_prompt_budget=2000)
    req = compiler.compile(snapshot, "implement", task_prompt="执行填槽")

    assert req.setting_sources is None
    assert req.persist_session is False
    assert str(snap_dir.resolve()) in req.allowed_read_roots

    # globs 剪枝：auth 规约彻底不出现
    assert "rule:auth" in req.pruned_assets
    assert "AUTH_ONLY_RULE_BODY" not in req.system_prompt

    # 短规约内联
    assert "rule:coupon" in req.inlined_assets
    assert "SHORT_COUPON_RULE_BODY" in req.system_prompt

    # 超长规约与 alwaysApply:false 降级为索引（正文不进 system_prompt，给出冻结只读路径）
    assert "rule:long" in req.indexed_assets
    assert "LONG_RULE_SECRET_LINE" not in req.system_prompt
    assert parsed["rule:long"].frozen_path in req.system_prompt

    assert "rule:optional" in req.indexed_assets
    assert "OPTIONAL_PERF_BODY" not in req.system_prompt

    # Skill 主正文内联，但 references/ 与 scripts/ 永不内联，只暴露冻结快照路径
    assert "skill:clone" in req.inlined_assets
    assert "SKILL_MAIN_INSTRUCTIONS" in req.system_prompt
    assert "NEVER_INLINE_REFERENCE_CONTENT" not in req.system_prompt
    assert "NEVER_INLINE_SCRIPT_CONTENT" not in req.system_prompt
    assert "references/big_ref.md" in req.system_prompt
    assert "scripts/verify.py" in req.system_prompt
    expected_ref_path = str(
        Path(parsed["skill:clone"].frozen_path).parent / "references/big_ref.md"
    )
    assert expected_ref_path in req.system_prompt
    assert Path(expected_ref_path).exists()


def test_compiler_strips_write_tools_for_readonly_node(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()

    snapshot = FrozenSnapshot(
        project_root=str(proj.resolve()),
        plan=PlanIR(requirement="调研退款模块", forbidden_paths=["core/auth"]),
        assets={
            "agent-research": ParsedAsset(
                id="agent-research",
                kind=AssetKind.AGENT,
                rel_path="agents/research.md",
                resolved_path=str(proj / "agents/research.md"),
                body="你是只读调研代理。",
                blob_hash="abc",
                git_state=GitVerifyState.CLEAN,
            ),
            "skill-read": ParsedAsset(
                id="skill-read",
                kind=AssetKind.SKILL,
                rel_path="skills/read/SKILL.md",
                resolved_path=str(proj / "skills/read/SKILL.md"),
                allowed_tools=["Read", "Write"],
                body="先读结构。",
                blob_hash="def",
                git_state=GitVerifyState.CLEAN,
            ),
        },
        nodes={
            "research": NodeSpec(
                id="research",
                role="researcher",
                agent_asset_id="agent-research",
                skill_asset_ids=["skill-read"],
                tools=["Read"],
                allowed_tools=["Read"],
                allowed_write_paths=[],
                permission_mode="plan",
            )
        },
    )

    compiler = NodeCompiler(extra_env={"CODEBUDDY_BASE_URL": "https://example.internal/v2"})
    req = compiler.compile(snapshot, "research", task_prompt="分析现状")

    assert req.setting_sources is None
    assert req.persist_session is False
    assert "Write" not in req.tools
    assert req.env["CODEBUDDY_BASE_URL"] == "https://example.internal/v2"


def test_compiler_pins_merged_acceptance_commands_before_boundaries(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()

    base_assets = {
        "agent:impl": ParsedAsset(
            id="agent:impl",
            kind=AssetKind.AGENT,
            rel_path="preset://implementer",
            resolved_path="preset://implementer",
            body="你是实施代理。",
            blob_hash="preset",
            git_state=GitVerifyState.CLEAN,
        )
    }
    base_nodes = {
        "implement": NodeSpec(
            id="implement",
            role="implementer",
            agent_asset_id="agent:impl",
            tools=["Read", "Edit"],
            allowed_tools=["Read"],
            allowed_write_paths=["src"],
        )
    }

    # 1. 有验收命令：合并去重并置尾于 `## 运行边界` 之前
    snapshot_with_cmds = FrozenSnapshot(
        project_root=str(proj.resolve()),
        plan=PlanIR(
            requirement="实现接口",
            acceptance_commands=["npm run build", "pytest -q"],
        ),
        acceptance_commands=["npm run lint", "npm run build", "  "],
        assets=base_assets,
        nodes=base_nodes,
    )
    compiler = NodeCompiler()
    req = compiler.compile(snapshot_with_cmds, "implement", task_prompt="执行")

    gate_header = "## 出口验收闸门（硬约束，完成后编排器将自动执行）"
    boundary_header = "## 运行边界"
    assert gate_header in req.system_prompt
    assert boundary_header in req.system_prompt
    assert req.system_prompt.index(gate_header) < req.system_prompt.index(boundary_header)

    gate_section = req.system_prompt[
        req.system_prompt.index(gate_header) : req.system_prompt.index(boundary_header)
    ]
    assert "- `npm run lint`" in gate_section
    assert "- `npm run build`" in gate_section
    assert "- `pytest -q`" in gate_section
    assert gate_section.count("npm run build") == 1
    assert "请确保实现满足上述全部命令的零错误退出码；不可跳过。" in gate_section

    # 2. 无验收命令：不产生多余空段落
    snapshot_empty = FrozenSnapshot(
        project_root=str(proj.resolve()),
        plan=PlanIR(requirement="无命令任务"),
        acceptance_commands=[],
        assets=base_assets,
        nodes=base_nodes,
    )
    req_empty = compiler.compile(snapshot_empty, "implement", task_prompt="执行")
    assert "## 出口验收闸门" not in req_empty.system_prompt
