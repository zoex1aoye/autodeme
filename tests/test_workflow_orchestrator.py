"""端到端离线测试：多项目隔离、默认 4 阶段与自定义阶段流转、双会话并行、闸门阻断与回滚。"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import aiosqlite
import pytest

from autodeme.assets.presets import default_4_stage_template
from autodeme.compiler.compiler import NodeCompiler
from autodeme.compiler.scaffold import (
    check_python_ast_conformance,
    generate_python_skeleton_from_reference,
)
from autodeme.ledger.store import LedgerStore
from autodeme.models import (
    AssetBinding,
    AssetKind,
    AssetLink,
    BranchStrategy,
    FrozenSnapshot,
    GateCheckResult,
    GitConventionConfig,
    GitVerifyState,
    LoadStrategy,
    NodeSpec,
    PlanIR,
    StageMode,
    TaskStatus,
)
from autodeme.sdk_adapter.adapter import FakeRunner, NodeRunOutput
from autodeme.workflow.machine import OrchestratorService


def _init_git_sample_repo(repo: Path) -> None:
    (repo / ".codebuddy/rules").mkdir(parents=True)
    (repo / ".codebuddy/skills/clone/references").mkdir(parents=True)
    (repo / ".codebuddy/agents").mkdir(parents=True)
    (repo / "modules/refund").mkdir(parents=True)

    (repo / ".codebuddy/rules/service.md").write_text(
        "---\ndescription: 服务层规范\n---\n规则 V1：必须带中文 docstring。\n",
        encoding="utf-8",
    )
    (repo / ".codebuddy/skills/clone/SKILL.md").write_text(
        "---\nname: clone\ndescription: 填槽技能\n"
        "allowed-tools: Read, Edit\n---\n按参考模块填充槽位。\n",
        encoding="utf-8",
    )
    (repo / ".codebuddy/skills/clone/references/checklist.md").write_text(
        "Checklist V1\n", encoding="utf-8"
    )
    (repo / ".codebuddy/agents/custom-dev.md").write_text(
        "---\nname: custom-dev\ndescription: 项目自定义开发代理\n"
        "tools: Read, Edit, Write\nmemory: project\n---\n按规范实现。\n",
        encoding="utf-8",
    )
    (repo / "modules/refund/service.py").write_text(
        "def submit_refund(amount: int, applicant: str) -> dict:\n"
        '    """提交退款审批。"""\n'
        '    return {"biz": "refund", "amount": amount, "applicant": applicant}\n',
        encoding="utf-8",
    )

    subprocess.check_call(["git", "-C", str(repo), "init"], stdout=subprocess.DEVNULL)
    subprocess.check_call(["git", "-C", str(repo), "config", "user.email", "t@e.com"])
    subprocess.check_call(["git", "-C", str(repo), "config", "user.name", "T"])
    subprocess.check_call(["git", "-C", str(repo), "add", "-A"])
    subprocess.check_call(
        ["git", "-C", str(repo), "commit", "-m", "init"], stdout=subprocess.DEVNULL
    )


def _init_nongit_sample_proj(proj: Path) -> None:
    (proj / ".codebuddy/rules").mkdir(parents=True)
    (proj / "modules/alpha").mkdir(parents=True)
    (proj / "modules/beta").mkdir(parents=True)
    (proj / ".codebuddy/rules/plain.md").write_text("# NonGit Rule V1\n", encoding="utf-8")
    (proj / "modules/alpha/item.py").write_text("A = 1\n", encoding="utf-8")
    (proj / "modules/beta/item.py").write_text("B = 1\n", encoding="utf-8")


async def test_multi_project_isolation_and_default_4_stage_flow(tmp_path: Path) -> None:
    git_repo = tmp_path / "git_repo"
    git_repo.mkdir()
    _init_git_sample_repo(git_repo)

    nongit_dir = tmp_path / "nongit_proj"
    nongit_dir.mkdir()
    _init_nongit_sample_proj(nongit_dir)

    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()

    def fake_handler(req, guard) -> NodeRunOutput:
        if req.node_id in {"req", "plan"}:
            # 对话对齐阶段必须是严格只读
            assert req.allowed_write_paths == []
            assert "Edit" not in req.tools and "Write" not in req.tools
            return NodeRunOutput(
                ok=True,
                summary=f"[{req.node_id}] 已对齐方案要点",
                session_id=f"s-{req.node_id}",
            )

        # 实施阶段（autonomous_write）：验证上游闲聊废话已被丢弃
        assert "上游闲聊废话MARKER" not in req.system_prompt
        assert "上游闲聊废话MARKER" not in req.task_prompt

        # 越界写参考模块必须被 PathGuard 拒绝
        ok_forbid, reason = guard.check_write("modules/refund/service.py")
        assert ok_forbid is False

        # 合法写入隔离工作树中的目标文件
        ok_target, resolved = guard.check_write("modules/coupon/service.py")
        assert ok_target is True
        Path(resolved).parent.mkdir(parents=True, exist_ok=True)
        Path(resolved).write_text(
            "def submit_coupon(amount: int, applicant: str) -> dict:\n"
            '    """提交优惠券审批。"""\n'
            '    return {"biz": "coupon", "amount": amount, "applicant": applicant}\n',
            encoding="utf-8",
        )
        return NodeRunOutput(
            ok=True,
            summary="已完成 coupon 槽位实现",
            session_id="s-impl",
            modified_files=[resolved],
            blocked_writes=[f"Edit:modules/refund/service.py ({reason})"],
            raw_log="FULL_EXEC_LOG",
        )

    runner = FakeRunner(fake_handler)
    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=runner)

    # 注册两个独立项目（一个 Git、一个非 Git）
    proj_git = await orch.register_project(git_repo, name="GitDemo", template="default_4")
    proj_nongit = await orch.register_project(nongit_dir, name="PlainDemo", template="default_4")
    assert proj_git.is_git_repo is True
    assert proj_nongit.is_git_repo is False
    assert len(await orch.list_projects()) == 2

    # 核验非 Git 项目资产：初始 CLEAN -> 修改 -> DIRTY -> 刷新基线 -> CLEAN
    reports_ng1 = await orch.verify_project_assets(proj_nongit.project_id)
    assert len(reports_ng1) == 1
    assert reports_ng1[0].state == GitVerifyState.CLEAN
    (nongit_dir / ".codebuddy/rules/plain.md").write_text("# NonGit Rule V2\n", encoding="utf-8")
    reports_ng2 = await orch.verify_project_assets(proj_nongit.project_id)
    assert reports_ng2[0].state == GitVerifyState.DIRTY
    assert "+# NonGit Rule V2" in reports_ng2[0].diff_preview
    await orch.refresh_asset_baseline(proj_nongit.project_id, "rule:plain")
    reports_ng3 = await orch.verify_project_assets(proj_nongit.project_id)
    assert reports_ng3[0].state == GitVerifyState.CLEAN

    # 给 Git 项目的 implement 阶段绑定扫描出来的 rule 与 skill
    updated_stages = []
    for st in proj_git.stages:
        if st.id == "implement":
            st = st.model_copy(
                update={
                    "rule_bindings": [
                        AssetBinding(asset_id="rule:service", load_strategy=LoadStrategy.AUTO)
                    ],
                    "skill_bindings": [
                        AssetBinding(asset_id="skill:clone", load_strategy=LoadStrategy.AUTO)
                    ],
                }
            )
        updated_stages.append(st)
    proj_git = await orch.update_project_config(
        proj_git.model_copy(update={"stages": updated_stages})
    )

    # 创建 Git 项目会话并走完默认 4 阶段：req -> plan -> implement -> verify
    sess = await orch.create_session(
        proj_git.project_id,
        title="新增优惠券模块",
        requirement="参照退款模块新增优惠券模块",
    )
    assert sess.current_stage is not None and sess.current_stage.id == "req"

    # Stage 1: req 对话对齐（故意带闲聊废话 MARKER，验证不会透传到 implement）
    sess = await orch.run_stage_turn(sess.task_id, "上游闲聊废话MARKER：请帮我明确优惠券审批需求")
    assert len(sess.messages) == 2
    assert "req" in sess.artifacts

    # 冻结 req -> 推进到 plan
    sess = await orch.freeze_and_advance(sess.task_id)
    assert sess.artifacts["req"].frozen is True
    assert sess.current_stage is not None and sess.current_stage.id == "plan"

    # Stage 2: plan 对话对齐并收敛 PlanIR
    converged_plan = PlanIR(
        version=2,
        requirement="参照退款模块新增优惠券模块",
        summary="新建 modules/coupon/service.py",
        reference_module="modules/refund/service.py",
        target_files=["modules/coupon/service.py"],
        forbidden_paths=["modules/refund"],
    )
    sess = await orch.run_stage_turn(
        sess.task_id, "确认目标文件与禁改区", plan_update=converged_plan
    )
    assert sess.plan.target_files == ["modules/coupon/service.py"]

    # Stage 3 & 4: 冻结 plan -> 自动在独立 worktree 中生成骨架 + 实施 + 跑 AST 硬闸门
    def scaffold(snap: FrozenSnapshot) -> list[str]:
        work_dir = snap.execution_cwd or snap.project_root
        return generate_python_skeleton_from_reference(
            work_dir,
            "modules/refund/service.py",
            "modules/coupon/service.py",
            name_replacements={"refund": "coupon", "退款": "优惠券"},
        ).created_files

    def ast_gate(snap: FrozenSnapshot) -> GateCheckResult:
        work_dir = snap.execution_cwd or snap.project_root
        return check_python_ast_conformance(
            work_dir,
            "modules/refund/service.py",
            "modules/coupon/service.py",
            name_replacements={"refund": "coupon"},
        )

    done = await orch.freeze_and_advance(
        sess.task_id,
        scaffold_fn=scaffold,
        gates=[ast_gate],
    )
    assert done.status == TaskStatus.DONE
    assert done.worktree_path is not None and Path(done.worktree_path).exists()
    assert done.snapshot is not None and done.snapshot.snapshot_assets_dir is not None
    assert "modules/coupon/service.py" in await orch.get_session_diff(done.task_id)
    # 主工作区保持干净，改动仅隔离在 worktree 中
    assert not (git_repo / "modules/coupon/service.py").exists()

    # 验证多项目会话隔离：非 Git 项目的会话列表应为空
    assert len(await orch.list_sessions(proj_git.project_id)) == 1
    assert len(await orch.list_sessions(proj_nongit.project_id)) == 0

    # 事后修改原规约不影响冻结快照
    (git_repo / ".codebuddy/rules/service.md").write_text("规则 V2：篡改", encoding="utf-8")
    reloaded = await orch.get_session(done.task_id)
    assert reloaded.snapshot is not None
    assert "规则 V1" in reloaded.snapshot.assets["rule:service"].body


async def test_custom_7_stage_skip_and_authorized_git_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo7"
    repo.mkdir()
    _init_git_sample_repo(repo)

    ledger = LedgerStore(tmp_path / "ledger7.sqlite3")
    await ledger.init()

    def handler(req, guard) -> NodeRunOutput:
        if req.node_id == "implement":
            ok, resolved = guard.check_write("modules/coupon/service.py")
            assert ok is True
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            Path(resolved).write_text("COUPON = 1\n", encoding="utf-8")
            # 同时故意写入一个未声明的临时文件到 worktree，验证 authorize_git_commit 绝不提交它
            (Path(req.cwd) / "scratch.tmp").write_text("ignore me\n", encoding="utf-8")
            return NodeRunOutput(ok=True, summary="已实现", modified_files=[resolved])
        return NodeRunOutput(ok=True, summary=f"ok:{req.node_id}")

    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(handler))
    proj = await orch.register_project(repo, template="default_4")
    # 基于 default_4 追加自定义可跳过设计阶段与授权 git_commit 阶段，验证自定义阶段引擎与提交授权
    custom_stages = default_4_stage_template()
    design_stage = custom_stages[1].model_copy(
        update={"id": "design", "name": "架构设计", "allow_skip": True}
    )
    code_plan_stage = custom_stages[1].model_copy(update={"id": "code_plan", "name": "代码方案"})
    test_plan_stage = custom_stages[1].model_copy(
        update={"id": "test_plan", "name": "测试方案", "allow_skip": True}
    )
    git_commit_stage = custom_stages[3].model_copy(
        update={
            "id": "git_commit",
            "name": "Git 提交",
            "mode": StageMode.GIT_ACTION,
            "agent_id": "git-committer",
            "allow_skip": True,
        }
    )
    proj = await orch.update_project_config(
        proj.model_copy(
            update={
                "stages": [
                    custom_stages[0],
                    design_stage,
                    code_plan_stage,
                    test_plan_stage,
                    custom_stages[2],
                    custom_stages[3],
                    git_commit_stage,
                ]
            }
        )
    )
    assert len(proj.stages) == 7

    sess = await orch.create_session(
        proj.project_id,
        title="7阶段含人工授权提交",
        requirement="新增 coupon 模块",
        plan=PlanIR(requirement="新增 coupon", target_files=["modules/coupon/service.py"]),
    )

    # req 不可跳过
    with pytest.raises(RuntimeError, match="不允许跳过"):
        await orch.skip_current_stage(sess.task_id)

    # req -> design
    sess = await orch.freeze_and_advance(sess.task_id)
    assert sess.current_stage is not None and sess.current_stage.id == "design"
    # design allow_skip=True -> 跳过进入 code_plan
    sess = await orch.skip_current_stage(sess.task_id)
    assert sess.current_stage is not None and sess.current_stage.id == "code_plan"
    # code_plan -> test_plan -> 跳过进入 implement 准备
    sess = await orch.freeze_and_advance(sess.task_id)
    assert sess.current_stage is not None and sess.current_stage.id == "test_plan"
    # test_plan 直接冻结推进 -> 进入 implement -> 自动跑 verify -> 停在 git_commit 等待人工授权
    sess = await orch.freeze_and_advance(sess.task_id)
    assert sess.current_stage is not None
    assert sess.current_stage.mode == StageMode.GIT_ACTION
    assert sess.status == TaskStatus.AWAITING_APPROVAL

    # 尝试提交未声明文件必须被拒绝
    with pytest.raises(RuntimeError, match="不在任务声明白名单内"):
        await orch.authorize_git_commit(sess.task_id, "bad commit", files=["scratch.tmp"])

    # 人工显式授权提交声明文件 -> DONE，且仅提交声明文件
    committed = await orch.authorize_git_commit(sess.task_id, "feat: add coupon module")
    assert committed.status == TaskStatus.DONE
    assert committed.worktree_path is not None
    committed_files = subprocess.check_output(
        ["git", "-C", committed.worktree_path, "show", "--pretty=", "--name-only", "HEAD"],
        text=True,
    ).splitlines()
    assert committed_files == ["modules/coupon/service.py"]


async def test_parallel_sessions_same_project_git_and_nongit_rollback(tmp_path: Path) -> None:
    # 1. 同一个 Git 项目下双会话并行执行（独立 worktree 互不冲突）
    repo = tmp_path / "parallel_git"
    repo.mkdir()
    _init_git_sample_repo(repo)
    ledger = LedgerStore(tmp_path / "ledger_p.sqlite3")
    await ledger.init()

    both_running = asyncio.Event()
    running_cnt = 0

    async def parallel_handler(req, guard) -> NodeRunOutput:
        nonlocal running_cnt
        running_cnt += 1
        if running_cnt == 2:
            both_running.set()
        await asyncio.wait_for(both_running.wait(), timeout=3.0)
        target = req.allowed_write_paths[0]
        ok, resolved = guard.check_write(target)
        assert ok is True
        Path(resolved).parent.mkdir(parents=True, exist_ok=True)
        Path(resolved).write_text(f"# written by {target}\n", encoding="utf-8")
        return NodeRunOutput(ok=True, summary=f"done {target}", modified_files=[resolved])

    orch = OrchestratorService(
        ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(parallel_handler)
    )
    proj = await orch.register_project(repo, template="default_4")
    # 简化为 2 阶段：plan -> implement -> verify
    two_stages = [s for s in proj.stages if s.id in {"plan", "implement", "verify"}]
    proj = await orch.update_project_config(proj.model_copy(update={"stages": two_stages}))

    s1 = await orch.create_session(
        proj.project_id,
        title="并行任务1",
        requirement="写模块A",
        plan=PlanIR(requirement="写A", target_files=["modules/mod_a/a.py"]),
    )
    s2 = await orch.create_session(
        proj.project_id,
        title="并行任务2",
        requirement="写模块B",
        plan=PlanIR(requirement="写B", target_files=["modules/mod_b/b.py"]),
    )

    r1, r2 = await asyncio.gather(
        orch.freeze_and_advance(s1.task_id),
        orch.freeze_and_advance(s2.task_id),
    )
    assert both_running.is_set()
    assert r1.status == TaskStatus.DONE and r2.status == TaskStatus.DONE
    assert r1.worktree_path != r2.worktree_path
    assert (Path(r1.worktree_path or "") / "modules/mod_a/a.py").exists()
    assert (Path(r2.worktree_path or "") / "modules/mod_b/b.py").exists()

    # 2. 非 Git 项目会话执行 + 一键回滚
    nongit_dir = tmp_path / "nongit_rb"
    nongit_dir.mkdir()
    _init_nongit_sample_proj(nongit_dir)

    def ng_handler(req, guard) -> NodeRunOutput:
        for rel in req.allowed_write_paths:
            ok, resolved = guard.check_write(rel)
            assert ok is True
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            Path(resolved).write_text("MODIFIED = True\n", encoding="utf-8")
        return NodeRunOutput(ok=True, summary="已修改非Git文件")

    orch_ng = OrchestratorService(
        ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(ng_handler)
    )
    proj_ng = await orch_ng.register_project(nongit_dir, template="default_4")
    proj_ng = await orch_ng.update_project_config(
        proj_ng.model_copy(
            update={
                "stages": [s for s in proj_ng.stages if s.id in {"plan", "implement", "verify"}]
            }
        )
    )
    s_ng = await orch_ng.create_session(
        proj_ng.project_id,
        title="非Git写入并回滚",
        requirement="改 alpha 并新建 gamma",
        plan=PlanIR(
            requirement="修改与新建",
            target_files=["modules/alpha/item.py", "modules/gamma/created.py"],
        ),
    )
    s_ng_done = await orch_ng.freeze_and_advance(s_ng.task_id)
    assert s_ng_done.status == TaskStatus.DONE
    assert s_ng_done.backup_dir is not None
    assert (nongit_dir / "modules/alpha/item.py").read_text(encoding="utf-8") == "MODIFIED = True\n"
    assert (nongit_dir / "modules/gamma/created.py").exists()
    assert "+MODIFIED = True" in await orch_ng.get_session_diff(s_ng_done.task_id)

    # 一键回滚：旧文件恢复 A = 1，新建文件删除
    restored = await orch_ng.rollback_non_git_session(s_ng_done.task_id)
    assert set(restored) == {"modules/alpha/item.py", "modules/gamma/created.py"}
    assert (nongit_dir / "modules/alpha/item.py").read_text(encoding="utf-8") == "A = 1\n"
    assert not (nongit_dir / "modules/gamma/created.py").exists()


async def test_gate_failure_blocks_session_never_silent_success(tmp_path: Path) -> None:
    repo = tmp_path / "repo_fail"
    repo.mkdir()
    _init_git_sample_repo(repo)
    ledger = LedgerStore(tmp_path / "ledger_fail.sqlite3")
    await ledger.init()

    # 模拟实施代理偷懒不填槽位
    runner = FakeRunner(
        lambda req, _g: NodeRunOutput(ok=True, summary="我宣称改完了", session_id="s-lazy")
    )
    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=runner)
    proj = await orch.register_project(repo, template="default_4")
    proj = await orch.update_project_config(
        proj.model_copy(
            update={"stages": [s for s in proj.stages if s.id in {"plan", "implement", "verify"}]}
        )
    )

    sess = await orch.create_session(
        proj.project_id,
        title="测试闸门拦截偷懒代理",
        requirement="新增模块",
        plan=PlanIR(requirement="新增", target_files=["modules/coupon/service.py"]),
    )

    def scaffold(snap: FrozenSnapshot) -> list[str]:
        work_dir = snap.execution_cwd or snap.project_root
        return generate_python_skeleton_from_reference(
            work_dir,
            "modules/refund/service.py",
            "modules/coupon/service.py",
            name_replacements={"refund": "coupon"},
        ).created_files

    def ast_gate(snap: FrozenSnapshot) -> GateCheckResult:
        work_dir = snap.execution_cwd or snap.project_root
        return check_python_ast_conformance(
            work_dir,
            "modules/refund/service.py",
            "modules/coupon/service.py",
            name_replacements={"refund": "coupon"},
        )

    blocked = await orch.freeze_and_advance(
        sess.task_id,
        scaffold_fn=scaffold,
        gates=[ast_gate],
    )
    assert blocked.status == TaskStatus.BLOCKED
    assert blocked.error_message is not None and "未实现" in blocked.error_message


async def test_legacy_low_level_api_still_works(tmp_path: Path) -> None:
    repo = tmp_path / "legacy_repo"
    repo.mkdir()
    _init_git_sample_repo(repo)
    ledger = LedgerStore(tmp_path / "legacy.sqlite3")
    await ledger.init()

    links = [
        AssetLink(id="agent-dev", kind=AssetKind.AGENT, rel_path=".codebuddy/agents/custom-dev.md"),
        AssetLink(id="rule-svc", kind=AssetKind.RULE, rel_path=".codebuddy/rules/service.md"),
    ]
    orch = OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=FakeRunner(lambda req, _g: NodeRunOutput(ok=True, summary=f"ok:{req.node_id}")),
    )
    task = await orch.create_task(
        project_root=repo,
        title="低层兼容测试",
        plan=PlanIR(requirement="调研", target_files=["modules/refund/service.py"]),
    )
    task = await orch.run_research_node(
        task.task_id,
        asset_links=links,
        research_node=NodeSpec(
            id="research", role="r", agent_asset_id="agent-dev", allowed_write_paths=[]
        ),
        task_prompt="只读调研",
    )
    assert task.status == TaskStatus.AWAITING_APPROVAL


async def test_quick_blank_session_auto_title_focus_paths_and_delete_project(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "quick_repo"
    repo.mkdir()
    _init_git_sample_repo(repo)
    keep_source_file = repo / "modules/refund/service.py"
    original_source = keep_source_file.read_text(encoding="utf-8")

    ledger = LedgerStore(tmp_path / "ledger_quick.sqlite3")
    await ledger.init()

    fail_title_mode = {"fail": False}

    def handler(req, guard) -> NodeRunOutput:
        if req.node_id == "__title__":
            assert req.tools == []
            assert req.max_turns == 1
            assert req.setting_sources is None
            assert req.persist_session is False
            if fail_title_mode["fail"]:
                raise RuntimeError("模拟标题生成模型超时")
            return NodeRunOutput(ok=True, summary="「订单导出接口改造」", session_id="s-title")

        if req.node_id in {"req", "plan"}:
            # 验证 focus_paths 注入 Prompt 且 TMPDIR/TEMP/TMP 注入 env
            assert "优先关注路径" in req.system_prompt
            assert "modules/refund/service.py" in req.system_prompt
            assert req.env.get("TMPDIR") == req.allowed_temp_paths[0]
            assert req.env.get("TEMP") == req.allowed_temp_paths[0]
            assert req.env.get("TMP") == req.allowed_temp_paths[0]
            return NodeRunOutput(ok=True, summary=f"[{req.node_id}] 已只读分析关联模块")

        # 实施阶段：验证无需手填 target_files 时默认允许写工作区与临时目录，拒绝 .git/
        assert req.allowed_write_paths == ["."]
        assert len(req.allowed_temp_paths) == 1
        assert guard.check_write(".git/HEAD")[0] is False
        ok_tmp, tmp_file = guard.check_write(Path(req.allowed_temp_paths[0]) / "note.txt")
        assert ok_tmp is True
        Path(tmp_file).write_text("temp ok", encoding="utf-8")

        ok_ws, ws_file = guard.check_write("modules/export/handler.py")
        assert ok_ws is True
        Path(ws_file).parent.mkdir(parents=True, exist_ok=True)
        Path(ws_file).write_text("EXPORT_OK = True\n", encoding="utf-8")
        return NodeRunOutput(ok=True, summary="已实现导出模块", modified_files=[ws_file])

    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(handler))
    proj = await orch.register_project(repo, name="QuickProj", template="default_4")
    await orch.update_project_config(proj.model_copy(update={"acceptance_commands": ["true"]}))

    # 1. 极简零表单新建空白会话
    sess = await orch.create_session(proj.project_id)
    assert sess.title == "新会话"
    assert sess.auto_titled is False
    assert sess.plan.requirement == ""
    assert sess.temp_dir is not None and Path(sess.temp_dir).exists()

    # 2. 发送首条需求消息并附带可选关联模块 -> 自动回填 requirement 并注入 Prompt
    sess = await orch.run_stage_turn(
        sess.task_id,
        "参照退款模块新增订单导出接口，支持按日期分页导出",
        focus_paths_update=["modules/refund/service.py"],
    )
    assert sess.plan.requirement == "参照退款模块新增订单导出接口，支持按日期分页导出"
    assert sess.plan.focus_paths == ["modules/refund/service.py"]

    # 3. 自动生成会话标题（清洗书名号/引号）
    titled = await orch.generate_session_title(sess.task_id, sess.plan.requirement)
    assert titled.title == "订单导出接口改造"
    assert titled.auto_titled is True

    # 已命名会话不再被重复覆盖
    titled_again = await orch.generate_session_title(sess.task_id, "其他无关需求")
    assert titled_again.title == "订单导出接口改造"

    # 手动重命名
    renamed = await orch.rename_session(sess.task_id, "手工确认标题")
    assert renamed.title == "手工确认标题"

    # 4. 验证异常降级：runner 抛错时不中断，降级为首句前 18 字
    sess_fallback = await orch.create_session(proj.project_id)
    fail_title_mode["fail"] = True
    degraded = await orch.generate_session_title(
        sess_fallback.task_id,
        "### 修复库存扣减在高并发下的超卖竞态问题。补充压测用例。",
    )
    assert degraded.auto_titled is True
    assert degraded.title == "修复库存扣减在高并发下的超卖竞态问题"

    # 5. 未手填 target_files 直接推进至实施与验收（默认写边界 ["."] + temp_dir）
    fail_title_mode["fail"] = False
    sess = await orch.freeze_and_advance(sess.task_id)  # req -> plan
    done = await orch.freeze_and_advance(sess.task_id)  # plan -> implement -> verify -> DONE
    assert done.status == TaskStatus.DONE
    assert done.worktree_path is not None and Path(done.worktree_path).exists()
    wt_path = Path(done.worktree_path)
    tmp_dir_1 = Path(sess.temp_dir)
    tmp_dir_2 = Path(sess_fallback.temp_dir or "")

    # 6. 移除项目：账本与临时资源清理，但磁盘上的用户项目源码必须完好无损！
    await orch.delete_project(proj.project_id)
    assert await orch.list_projects() == []
    assert await orch.list_sessions(proj.project_id) == []
    assert await ledger.get_task(sess.task_id) is None
    assert not tmp_dir_1.exists()
    assert not tmp_dir_2.exists()
    assert not wt_path.exists()

    # 关键红线校验：用户磁盘项目目录与源码文件完好无损
    assert repo.exists() and repo.is_dir()
    assert keep_source_file.exists()
    assert keep_source_file.read_text(encoding="utf-8") == original_source


async def test_ledger_schema_migration_adds_missing_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "old_ledger.sqlite3"
    # 模拟旧版 tasks 表（缺少 temp_dir 与 auto_titled 列）
    async with aiosqlite.connect(db_path) as db:
        await db.execute(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL DEFAULT '',
                project_root TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL,
                stages_json TEXT NOT NULL DEFAULT '[]',
                current_stage_index INTEGER NOT NULL DEFAULT 0,
                worktree_path TEXT,
                branch_name TEXT,
                backup_dir TEXT,
                plan_json TEXT NOT NULL,
                snapshot_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await db.commit()

    ledger = LedgerStore(db_path)
    await ledger.init()

    async with aiosqlite.connect(db_path) as db, db.execute("PRAGMA table_info(tasks)") as cur:
        cols = {row[1] for row in await cur.fetchall()}
    assert "temp_dir" in cols
    assert "auto_titled" in cols
    assert "branch_strategy" in cols
    assert "base_branch" in cols
    assert "target_branch" in cols
    assert "commit_type" in cols
    assert "commit_scope" in cols
    assert "commit_draft" in cols
    assert "branch_locked" in cols

    async with aiosqlite.connect(db_path) as db, db.execute("PRAGMA table_info(projects)") as cur:
        proj_cols = {row[1] for row in await cur.fetchall()}
    assert "git_conventions_json" in proj_cols
    assert "acceptance_commands_json" in proj_cols


async def test_probe_two_step_import_metadata_lock_and_strategy_a_merge(tmp_path: Path) -> None:
    repo = tmp_path / "wizard_repo"
    repo.mkdir()
    _init_git_sample_repo(repo)
    ledger = LedgerStore(tmp_path / "ledger_wizard.sqlite3")
    await ledger.init()

    def handler(req, guard) -> NodeRunOutput:
        if req.node_id == "__title__":
            return NodeRunOutput(
                ok=True,
                summary=(
                    '{"title": "新增优惠券审批", "type": "feat", '
                    '"scope": "coupon", "slug": "coupon-approval"}'
                ),
            )
        if req.node_id == "implement":
            ok, resolved = guard.check_write("modules/coupon/service.py")
            assert ok is True
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            Path(resolved).write_text("APPROVED = True\n", encoding="utf-8")
            return NodeRunOutput(ok=True, summary="已实现优惠券审批", modified_files=[resolved])
        return NodeRunOutput(ok=True, summary=f"ok:{req.node_id}")

    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(handler))

    # 1. Step 1 只读探测：不落库
    probe = await orch.probe_project_directory(repo)
    assert probe["is_git_repo"] is True
    assert probe["current_branch"] in probe["local_branches"]
    discovered = list(probe["discovered_assets"])
    assert len(discovered) >= 2
    assert await orch.list_projects() == []

    # 2. Step 2 提交勾选后的子集与自定义 Git 规范
    selected_subset = [link for link in discovered if link.kind == AssetKind.RULE]
    custom_conv = GitConventionConfig(
        branch_template="{type}/{month}/{slug}",
        commit_template="{type}({scope}): {subject}",
    )
    proj = await orch.register_project(
        repo,
        name="向导导入项目",
        template="default_4",
        selected_asset_links=selected_subset,
        git_conventions=custom_conv,
    )
    assert len(proj.asset_links) == len(selected_subset)
    cur_br, local_brs = await orch.get_project_branches(proj.project_id)
    assert cur_br == probe["current_branch"]
    assert cur_br in local_brs

    # 3. 新建会话自动带出当前检出分支作为 base_branch；generate_session_metadata 生成默认分支名
    sess_new = await orch.create_session(proj.project_id)
    assert sess_new.base_branch == cur_br
    assert sess_new.branch_strategy == BranchStrategy.NEW_BRANCH
    sess_new = await orch.generate_session_metadata(sess_new.task_id, "新增优惠券审批模块")
    assert sess_new.title == "新增优惠券审批"
    assert sess_new.commit_type == "feat"
    assert sess_new.commit_scope == "coupon"
    assert sess_new.commit_draft == "feat(coupon): 新增优惠券审批"
    assert sess_new.target_branch is not None
    assert sess_new.target_branch.startswith("feat/")
    assert sess_new.target_branch.endswith("/coupon-approval")
    assert sess_new.branch_locked is False

    # 4. 创建一个基线分支 develop，验证 NEW_BRANCH 实施时从指定 base_branch 切出 worktree
    subprocess.check_call(["git", "-C", str(repo), "branch", "develop"])
    dev_marker = repo / "develop_only.txt"
    subprocess.check_call(
        ["git", "-C", str(repo), "checkout", "develop"], stderr=subprocess.DEVNULL
    )
    dev_marker.write_text("from develop\n", encoding="utf-8")
    subprocess.check_call(["git", "-C", str(repo), "add", "develop_only.txt"])
    subprocess.check_call(
        ["git", "-C", str(repo), "commit", "-m", "develop marker"], stdout=subprocess.DEVNULL
    )
    subprocess.check_call(
        ["git", "-C", str(repo), "checkout", str(cur_br)], stderr=subprocess.DEVNULL
    )

    git_commit_stage = proj.stages[3].model_copy(
        update={
            "id": "git_commit",
            "name": "Git 提交",
            "mode": StageMode.GIT_ACTION,
            "agent_id": "git-committer",
            "allow_skip": True,
        }
    )
    proj_short = await orch.update_project_config(
        proj.model_copy(
            update={"stages": [proj.stages[0], proj.stages[2], proj.stages[3], git_commit_stage]}
        )
    )
    sess_from_dev = await orch.create_session(
        proj_short.project_id,
        title="基线分支切出测试",
        requirement="基于 develop 新增模块",
        plan=PlanIR(requirement="新增 coupon", target_files=["modules/coupon/service.py"]),
    )
    sess_from_dev = await orch.update_session_branch_config(
        sess_from_dev.task_id,
        branch_strategy=BranchStrategy.NEW_BRANCH,
        target_branch="feat/12/from-develop",
        base_branch="develop",
    )
    assert sess_from_dev.base_branch == "develop"
    assert sess_from_dev.target_branch == "feat/12/from-develop"
    await_dev_git = await orch.freeze_and_advance(sess_from_dev.task_id)
    assert await_dev_git.branch_name == "feat/12/from-develop"
    assert await_dev_git.worktree_path is not None
    assert (Path(await_dev_git.worktree_path) / "develop_only.txt").exists()

    # 5. 策略 A：未锁定时切换为 merge_into_existing 合入当前分支
    target_existing = str(cur_br)
    sess_new = await orch.update_session_branch_config(
        sess_new.task_id,
        branch_strategy=BranchStrategy.MERGE_INTO_EXISTING,
        target_branch=target_existing,
    )
    assert sess_new.branch_strategy == BranchStrategy.MERGE_INTO_EXISTING
    assert sess_new.target_branch == target_existing

    sess_a = await orch.create_session(
        proj_short.project_id,
        title="策略A合入测试",
        requirement="新增 coupon 模块",
        plan=PlanIR(requirement="新增 coupon", target_files=["modules/coupon/service.py"]),
    )
    sess_a = await orch.update_session_branch_config(
        sess_a.task_id,
        branch_strategy=BranchStrategy.MERGE_INTO_EXISTING,
        target_branch=target_existing,
    )
    await_git = await orch.freeze_and_advance(sess_a.task_id)
    assert await_git.branch_locked is True
    assert await_git.branch_name == f"autodeme/wt-{sess_a.task_id}"
    assert await_git.status == TaskStatus.AWAITING_APPROVAL

    # 锁定后禁止再修改分支策略/名称
    with pytest.raises(RuntimeError, match="已锁定"):
        await orch.update_session_branch_config(
            sess_a.task_id,
            branch_strategy=BranchStrategy.NEW_BRANCH,
            target_branch="feat/other",
        )

    # 授权提交并自动 FF 合入目标既定分支
    done = await orch.authorize_git_commit(sess_a.task_id, "feat(coupon): 新增优惠券审批")
    assert done.status == TaskStatus.DONE
    assert (repo / "modules/coupon/service.py").read_text(encoding="utf-8") == "APPROVED = True\n"


async def test_project_acceptance_commands_gate_pass_and_block(tmp_path: Path) -> None:
    repo = tmp_path / "repo_acc"
    repo.mkdir()
    _init_git_sample_repo(repo)
    ledger = LedgerStore(tmp_path / "ledger_acc.sqlite3")
    await ledger.init()

    def handler(req, guard) -> NodeRunOutput:
        if req.node_id == "implement":
            ok, resolved = guard.check_write("modules/coupon/service.py")
            assert ok is True
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            Path(resolved).write_text("OK = True\n", encoding="utf-8")
            return NodeRunOutput(ok=True, summary="已写入实现", modified_files=[resolved])
        return NodeRunOutput(ok=True, summary=f"ok:{req.node_id}")

    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(handler))
    proj = await orch.register_project(repo, template="default_4")
    short_stages = [s for s in proj.stages if s.id in {"plan", "implement", "verify"}]

    # 1. 成功命令：持久化验收命令 -> 验收阶段自动执行 -> DONE
    pass_cmd = "python3 -c 'print(\"acceptance ok\")'"
    proj = await orch.update_project_config(
        proj.model_copy(
            update={
                "stages": short_stages,
                "acceptance_commands": [pass_cmd],
            }
        )
    )
    reloaded_proj = await orch.get_project(proj.project_id)
    assert reloaded_proj.acceptance_commands == [pass_cmd]

    sess_ok = await orch.create_session(
        proj.project_id,
        title="验收命令通过测试",
        requirement="新增模块并通过验收命令",
        plan=PlanIR(requirement="新增模块", target_files=["modules/coupon/service.py"]),
    )
    done = await orch.freeze_and_advance(sess_ok.task_id)
    assert done.status == TaskStatus.DONE
    verify_receipt = next(r for r in done.receipts if r.node_id == "verify")
    cmd_gate = next(g for g in verify_receipt.gate_results if g.name == "acceptance_cmd_1")
    assert cmd_gate.passed is True
    assert cmd_gate.details_log_path is not None
    assert Path(cmd_gate.details_log_path).exists()
    assert "acceptance ok" in Path(cmd_gate.details_log_path).read_text(encoding="utf-8")

    # 2. 失败命令：验收阶段自动阻断为 BLOCKED，绝不静默成功，并落盘错误摘要
    fail_cmd = "python3 -c 'import sys; sys.stderr.write(\"build boom\\n\"); sys.exit(2)'"
    proj = await orch.update_project_config(
        proj.model_copy(update={"acceptance_commands": [fail_cmd]})
    )
    sess_fail = await orch.create_session(
        proj.project_id,
        title="验收命令失败阻断测试",
        requirement="新增模块但验收命令失败",
        plan=PlanIR(requirement="新增模块", target_files=["modules/coupon/service.py"]),
    )
    blocked = await orch.freeze_and_advance(sess_fail.task_id)
    assert blocked.status == TaskStatus.BLOCKED
    assert blocked.error_message is not None and "acceptance_cmd_1" in blocked.error_message
    fail_receipt = next(r for r in blocked.receipts if r.node_id == "verify")
    fail_gate = next(g for g in fail_receipt.gate_results if g.name == "acceptance_cmd_1")
    assert fail_gate.passed is False
    assert fail_gate.details_log_path is not None
    assert "build boom" in Path(fail_gate.details_log_path).read_text(encoding="utf-8")


async def test_final_text_preserved_and_reset_and_rerun_all_4_stages(tmp_path: Path) -> None:
    repo = tmp_path / "repo_reset4"
    repo.mkdir()
    _init_git_sample_repo(repo)

    ledger = LedgerStore(tmp_path / "ledger_reset4.sqlite3")
    await ledger.init()

    long_design = "方案设计详述：" + ("D" * 600)

    def handler(req, guard) -> NodeRunOutput:
        if req.node_id == "plan":
            return NodeRunOutput(
                ok=True,
                summary=long_design[:300],
                final_text=long_design,
            )
        if req.node_id == "implement":
            ok, resolved = guard.check_write("modules/demo/impl.py")
            assert ok is True
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)
            Path(resolved).write_text("VAL = 1\n", encoding="utf-8")
            return NodeRunOutput(
                ok=True,
                summary="实现完成",
                final_text="完整实现报告：" + ("I" * 400),
                modified_files=[resolved],
            )
        return NodeRunOutput(
            ok=True,
            summary=f"ok:{req.node_id}",
            final_text=f"完整输出:{req.node_id}:" + ("X" * 350),
        )

    orch = OrchestratorService(ledger=ledger, compiler=NodeCompiler(), runner=FakeRunner(handler))
    proj = await orch.register_project(repo, template="default_4")
    sess = await orch.create_session(
        proj.project_id,
        title="4阶段重置重跑回归",
        requirement="验证全4阶段重置与无截断产物",
        plan=PlanIR(requirement="验证重置", target_files=["modules/demo/impl.py"]),
    )

    # 1. Stage 1 (req) -> 运行并验证无截断 final_text
    sess = await orch.run_stage_turn(sess.task_id, "调研需求")
    assert len(sess.artifacts["req"].content_md) > 350
    sess = await orch.freeze_and_advance(sess.task_id)

    # 2. Stage 2 (plan) -> 运行并验证超过 300 字符的 final_text 完整保留
    sess = await orch.run_stage_turn(sess.task_id, "出具方案")
    assert sess.artifacts["plan"].content_md == long_design
    assert len(sess.artifacts["plan"].content_md) == len(long_design)

    # 重置只读阶段 plan，确认 req 冻结产物保留，plan 正文清空且修订号升级
    rev_before = sess.current_revision
    sess = await orch.reset_and_rerun_stage(sess.task_id, "plan", reason="重新设计方案")
    assert sess.current_revision == rev_before + 1
    assert sess.artifacts["req"].frozen is True
    assert sess.artifacts["plan"].content_md == ""

    # 重新产出 plan 并冻结推进至 implement
    sess = await orch.run_stage_turn(sess.task_id, "第二版方案")
    sess = await orch.freeze_and_advance(sess.task_id)

    # 3. Stage 3 (implement) 产物写入后，重置 implement 基点：
    #    - 必须保留 req/plan 冻结产物；
    #    - 必须创建隐藏归档 ref 并升级修订号；
    #    - 必须清空 implement 产物正文。
    sess = await orch.get_session(sess.task_id)
    assert sess.artifacts["implement"].content_md.startswith("完整实现报告：")
    rev_impl = sess.current_revision
    sess = await orch.reset_and_rerun_stage(sess.task_id, "implement", reason="基于设计重跑实现")
    assert sess.current_revision == rev_impl + 1
    assert sess.artifacts["req"].frozen is True
    assert sess.artifacts["plan"].frozen is True
    assert sess.artifacts["implement"].content_md == ""
    assert any("refs/autodeme/archive/" in (r.summary or "") for r in sess.receipts)

    # 4. verify / req 同样支持统一 reset_and_rerun_stage
    sess = await orch.reset_and_rerun_stage(sess.task_id, "verify", reason="重跑验收")
    assert sess.current_stage is not None and sess.current_stage.id == "verify"
    sess = await orch.reset_and_rerun_stage(sess.task_id, "req", reason="重来需求")
    assert sess.current_stage is not None and sess.current_stage.id == "req"
