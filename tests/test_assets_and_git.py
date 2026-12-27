"""测试：官方 Frontmatter 解析（屏蔽 memory）、资产扫描、快照冻结与双模核验。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autodeme.assets.git_verify import GitAssetVerifier
from autodeme.assets.presets import (
    default_4_stage_template,
    get_stage_template,
    list_preset_agents,
)
from autodeme.assets.resolver import (
    AssetResolutionError,
    AssetResolver,
    PathBoundaryError,
    compute_git_blob_sha1,
    freeze_assets_to_dir,
    scan_project_assets,
)
from autodeme.models import AssetKind, AssetLink, GitVerifyState


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _init_git_repo(repo: Path) -> str:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "rules").mkdir(parents=True)
    (repo / "rules/java.md").write_text("# Java Rule\n- No field injection\n", encoding="utf-8")
    (repo / "skills/clone/references").mkdir(parents=True)
    (repo / "skills/clone/scripts").mkdir(parents=True)
    (repo / "skills/clone/SKILL.md").write_text(
        "---\nname: clone\ndescription: 按模板克隆模块\n"
        "allowed-tools: Read, Edit\n---\n\n按模板填充槽位。\n",
        encoding="utf-8",
    )
    (repo / "skills/clone/references/spec.md").write_text(
        "# 参考规格\n字段要求\n", encoding="utf-8"
    )
    (repo / "skills/clone/scripts/check.py").write_text("print('ok')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline")
    return _git(repo, "rev-parse", "--short", "HEAD")


async def test_git_verifier_states(tmp_path: Path) -> None:
    repo = tmp_path / "proj"
    repo.mkdir()
    baseline = _init_git_repo(repo)
    verifier = GitAssetVerifier(repo)

    # 1. Clean
    clean_link = AssetLink(
        id="rule-java",
        kind=AssetKind.RULE,
        rel_path="rules/java.md",
        baseline_commit=baseline,
    )
    rep_clean = await verifier.verify_asset(clean_link)
    assert rep_clean.state == GitVerifyState.CLEAN
    assert rep_clean.current_blob_hash is not None

    # 2. Dirty（工作区未提交修改）
    (repo / "rules/java.md").write_text("# Java Rule\n- Updated line\n", encoding="utf-8")
    rep_dirty = await verifier.verify_asset(clean_link)
    assert rep_dirty.state == GitVerifyState.DIRTY
    assert "Updated line" in rep_dirty.diff_preview

    # 3. Committed Ahead（提交后领先于基线）
    _git(repo, "add", "rules/java.md")
    _git(repo, "commit", "-m", "update rule")
    rep_ahead = await verifier.verify_asset(clean_link)
    assert rep_ahead.state == GitVerifyState.COMMITTED_AHEAD
    assert len(rep_ahead.commits_ahead) == 1

    # 4. Untracked
    (repo / "rules/new.md").write_text("# New Rule\n", encoding="utf-8")
    untracked_link = AssetLink(id="rule-new", kind=AssetKind.RULE, rel_path="rules/new.md")
    rep_untracked = await verifier.verify_asset(untracked_link)
    assert rep_untracked.state == GitVerifyState.UNTRACKED


async def test_non_git_hash_and_difflib_verification(tmp_path: Path) -> None:
    proj = tmp_path / "nongit_proj"
    (proj / ".codebuddy/rules").mkdir(parents=True)
    rule_file = proj / ".codebuddy/rules/style.md"
    original_text = "# Style\n- Use type annotations\n"
    rule_file.write_text(original_text, encoding="utf-8")
    baseline_hash = compute_git_blob_sha1(original_text.encode("utf-8"))

    verifier = GitAssetVerifier(proj)
    assert await verifier.is_git_repo() is False

    link = AssetLink(id="rule:style", kind=AssetKind.RULE, rel_path=".codebuddy/rules/style.md")

    # 未传入基线时保持 NOT_A_GIT_REPO 语义
    rep_no_bl = await verifier.verify_asset(link)
    assert rep_no_bl.state == GitVerifyState.NOT_A_GIT_REPO

    # 传入基线哈希且文件未变 -> CLEAN
    rep_clean = await verifier.verify_asset(
        link,
        baseline_hash=baseline_hash,
        baseline_content=original_text,
    )
    assert rep_clean.state == GitVerifyState.CLEAN
    assert rep_clean.diff_preview == ""

    # 文件修改后 -> DIRTY 且生成行级 unified diff
    rule_file.write_text(
        "# Style\n- Use strict type annotations\n- Add docstrings\n", encoding="utf-8"
    )
    rep_dirty = await verifier.verify_asset(
        link,
        baseline_hash=baseline_hash,
        baseline_content=original_text,
    )
    assert rep_dirty.state == GitVerifyState.DIRTY
    assert (
        "-Use type annotations" in rep_dirty.diff_preview
        or "- Use type annotations" in rep_dirty.diff_preview
    )
    assert "+- Add docstrings" in rep_dirty.diff_preview


async def test_symlink_escape_and_broken_link_blocked(tmp_path: Path) -> None:
    outside = tmp_path / "secret.md"
    outside.write_text("TOP SECRET", encoding="utf-8")

    repo = tmp_path / "proj"
    repo.mkdir()
    _init_git_repo(repo)

    escape_link_path = repo / "rules/escape.md"
    escape_link_path.symlink_to(outside)

    broken_link_path = repo / "rules/broken.md"
    broken_link_path.symlink_to(repo / "rules/nonexistent.md")

    verifier = GitAssetVerifier(repo)
    resolver = AssetResolver(repo)

    trav = AssetLink(id="trav", kind=AssetKind.RULE, rel_path="../secret.md")
    assert (await verifier.verify_asset(trav)).state == GitVerifyState.OUT_OF_BOUNDS
    with pytest.raises(PathBoundaryError):
        resolver.load_asset(trav)

    esc = AssetLink(id="esc", kind=AssetKind.RULE, rel_path="rules/escape.md")
    assert (await verifier.verify_asset(esc)).state == GitVerifyState.OUT_OF_BOUNDS
    with pytest.raises(PathBoundaryError):
        resolver.load_asset(esc)

    brk = AssetLink(id="brk", kind=AssetKind.RULE, rel_path="rules/broken.md")
    assert (await verifier.verify_asset(brk)).state == GitVerifyState.BROKEN_LINK
    with pytest.raises(AssetResolutionError):
        resolver.load_asset(brk)


def test_official_codebuddy_agent_rule_skill_frontmatter_and_memory_stripped(
    tmp_path: Path,
) -> None:
    proj = tmp_path / "proj"
    (proj / ".codebuddy/agents").mkdir(parents=True)
    (proj / ".codebuddy/rules").mkdir(parents=True)
    (proj / ".codebuddy/skills/api-gen/references").mkdir(parents=True)
    (proj / ".codebuddy/skills/api-gen/assets").mkdir(parents=True)

    # 官方 .codebuddy/agents/*.md（故意带 memory 字段，解析器必须忽略它）
    (proj / ".codebuddy/agents/reviewer.md").write_text(
        "---\n"
        "name: reviewer\n"
        "description: 代码审查专家\n"
        "model: auto\n"
        "tools: Read, Glob, Grep\n"
        "disallowedTools: Write, Edit\n"
        "permissionMode: plan\n"
        "skills:\n"
        "  - api-gen\n"
        "maxTurns: 10\n"
        "effort: high\n"
        "memory: user\n"
        "---\n\n"
        "你负责只读代码审查。\n",
        encoding="utf-8",
    )

    # Rule 带 alwaysApply 与 globs
    (proj / ".codebuddy/rules/auth.md").write_text(
        "---\n"
        "description: 认证模块安全规约\n"
        "alwaysApply: false\n"
        "globs:\n"
        "  - modules/auth/**\n"
        "---\n\n"
        "所有接口必须校验签名。\n",
        encoding="utf-8",
    )

    # Skill 带 references/ 与 assets/
    (proj / ".codebuddy/skills/api-gen/SKILL.md").write_text(
        "---\n"
        "name: api-gen\n"
        "description: 接口代码生成技能\n"
        "allowed-tools: Read, Edit\n"
        "---\n\n"
        "按参考文件生成路由与 Schema。\n",
        encoding="utf-8",
    )
    (proj / ".codebuddy/skills/api-gen/references/schema.md").write_text(
        "# Schema 规范\n", encoding="utf-8"
    )
    (proj / ".codebuddy/skills/api-gen/assets/template.j2").write_text(
        "def {{ name }}(): pass\n", encoding="utf-8"
    )

    # 越界软链放在 .codebuddy/rules 下，scan_project_assets 必须忽略它
    outside = tmp_path / "evil.md"
    outside.write_text("EVIL", encoding="utf-8")
    (proj / ".codebuddy/rules/evil_link.md").symlink_to(outside)

    links = scan_project_assets(proj)
    link_map = {link.id: link for link in links}
    assert "agent:reviewer" in link_map
    assert "rule:auth" in link_map
    assert "skill:api-gen" in link_map
    assert "rule:evil_link" not in link_map

    resolver = AssetResolver(proj)
    agent = resolver.load_asset(link_map["agent:reviewer"])
    assert agent.description == "代码审查专家"
    assert agent.model == "auto"
    assert agent.tools == ["Read", "Glob", "Grep"]
    assert agent.disallowed_tools == ["Write", "Edit"]
    assert agent.permission_mode == "plan"
    assert agent.skills == ["api-gen"]
    assert agent.max_turns == 10
    assert agent.effort == "high"
    assert "memory" not in agent.metadata
    assert agent.char_count == len(agent.body)

    rule = resolver.load_asset(link_map["rule:auth"])
    assert rule.always_apply is False
    assert rule.globs == ["modules/auth/**"]

    skill = resolver.load_asset(link_map["skill:api-gen"])
    assert skill.allowed_tools == ["Read", "Edit"]
    assert skill.reference_files == ["references/schema.md", "assets/template.j2"]

    # 冻结资产到只读快照目录（含 Skill references/）
    snap_dir = proj / ".autodeme/snapshots/t-1/assets"
    parsed_map = {"agent:reviewer": agent, "rule:auth": rule, "skill:api-gen": skill}
    frozen_map = freeze_assets_to_dir(proj, parsed_map, snap_dir)
    assert set(frozen_map.keys()) == {"agent:reviewer", "rule:auth", "skill:api-gen"}

    frozen_ref = Path(frozen_map["skill:api-gen"]).parent / "references/schema.md"
    assert frozen_ref.exists()
    assert "Schema 规范" in frozen_ref.read_text(encoding="utf-8")

    # 事后篡改原文件，快照文件不受影响
    (proj / ".codebuddy/skills/api-gen/references/schema.md").write_text(
        "TAMPERED", encoding="utf-8"
    )
    assert "Schema 规范" in frozen_ref.read_text(encoding="utf-8")


def test_presets_and_templates() -> None:
    presets = list_preset_agents()
    assert len(presets) == 7
    ids = {p.id for p in presets}
    assert ids == {
        "req-analyst",
        "architect",
        "code-planner",
        "test-planner",
        "implementer",
        "verifier",
        "git-committer",
    }
    assert [s.id for s in default_4_stage_template()] == ["req", "plan", "implement", "verify"]
    assert [s.id for s in get_stage_template("default_4")] == [
        "req",
        "plan",
        "implement",
        "verify",
    ]
    with pytest.raises(ValueError, match="未知的工作流模板"):
        get_stage_template("full_7")

    # 校验核心预设保持语言无关，且具备先读真实类型/源码与逐项核对约束
    preset_map = {p.id: p for p in presets}
    forbidden_stack_tokens = (
        "vue",
        "react",
        "angular",
        "java",
        "spring",
        "python",
        "pytest",
        "rust",
        "cargo",
        "c#",
        "dotnet",
        "element-plus",
        "antd",
    )
    for agent_id in ("code-planner", "implementer", "verifier"):
        body_lower = preset_map[agent_id].body.lower()
        for token in forbidden_stack_tokens:
            assert token not in body_lower, f"预设 {agent_id} 不应硬编码技术栈关键词: {token}"

    assert "Read" in preset_map["code-planner"].body
    assert "类型声明/源码" in preset_map["code-planner"].body
    assert "逐项核对" in preset_map["code-planner"].body

    assert "Read" in preset_map["implementer"].body
    assert "类型声明/源码" in preset_map["implementer"].body
    assert "逐项实现" in preset_map["implementer"].body
    assert "git commit / push / merge" in preset_map["implementer"].body

    assert "逐项核对" in preset_map["verifier"].body
    assert "blocked" in preset_map["verifier"].body


def test_structured_commit_message_and_file_summary() -> None:
    from autodeme.assets.git_conventions import (
        build_commit_body_draft,
        render_commit_message,
        summarize_changed_files,
    )

    # 1. 带 scope / ticket / body
    full = render_commit_message(
        "{type}({scope}): {subject}",
        change_type="feat",
        scope="auth",
        subject="集成单点登录认证校验",
        ticket="PROJ-128",
        body="变更摘要：\n- 新增 token 校验",
    )
    assert full == "feat(auth): 集成单点登录认证校验 (PROJ-128)\n\n变更摘要：\n- 新增 token 校验"

    # 2. 空 scope / ticket / body 自动去括号与空行
    minimal = render_commit_message(
        "{type}({scope}): {subject}",
        change_type="fix",
        scope="",
        subject="修复边界越界",
        ticket="",
        body="",
    )
    assert minimal == "fix: 修复边界越界"

    # 3. 少量文件（≤5）直接列出路径
    small = summarize_changed_files(["auth/client.py", "auth/config.py", "tests/test_auth.py"])
    assert small == "涉及文件：3 个（auth/client.py, auth/config.py, tests/test_auth.py）"

    # 4. 大量文件（≥6）按前 2 层目录聚合，超过 5 组折叠为「其他目录」
    many_files = [
        "backend/auth/a.py",
        "backend/auth/b.py",
        "backend/auth/c.py",
        "backend/common/d.py",
        "backend/common/e.py",
        "frontend/views/f.vue",
        "docs/arch/g.md",
        "scripts/ci/h.sh",
        "tests/unit/i.py",
    ]
    grouped = summarize_changed_files(many_files)
    assert grouped.startswith("涉及文件：9 个\n")
    assert "- backend/auth/: 3 个" in grouped
    assert "- backend/common/: 2 个" in grouped
    assert "- 其他目录: " in grouped

    # 5. 自动预填 body 草稿
    body = build_commit_body_draft(
        summary="# 需求汇总\n新增登录态校验\n补充单元测试",
        files=["auth/a.py", "tests/test_a.py"],
        gate_status="闸门全部通过（2/2）",
    )
    assert "变更摘要：" in body
    assert "- 需求汇总" in body
    assert "涉及文件：2 个（auth/a.py, tests/test_a.py）" in body
    assert "验收状态：闸门全部通过（2/2）" in body
