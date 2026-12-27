"""NiceGUI 本地浏览器工作台离线冒烟测试（使用 FakeRunner 与内存 ASGI 模拟，不绑定端口）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from nicegui import core, ui
from nicegui.testing import user_simulation

from autodeme.compiler.compiler import NodeCompiler
from autodeme.ledger.store import LedgerStore
from autodeme.models import PlanIR, StageMode
from autodeme.ui.app import build_ui, create_demo_runner
from autodeme.ui.components.dir_picker import list_project_entries, list_subdirectories
from autodeme.workflow.machine import OrchestratorService


async def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init",),
        ("config", "user.email", "test@autodeme.local"),
        ("config", "user.name", "autodeme Test"),
    ):
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(repo),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()

    (repo / ".codebuddy" / "rules").mkdir(parents=True, exist_ok=True)
    (repo / ".codebuddy" / "rules" / "style.md").write_text(
        "---\ndescription: 代码规范\nalwaysApply: true\n---\n所有函数必须有类型注解。\n",
        encoding="utf-8",
    )
    (repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")

    for args in (("add", "."), ("commit", "-m", "init")):
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(repo),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()


async def _make_service(tmp_path: Path) -> OrchestratorService:
    ledger = LedgerStore(tmp_path / "ledger.sqlite3")
    await ledger.init()
    return OrchestratorService(
        ledger=ledger,
        compiler=NodeCompiler(),
        runner=create_demo_runner(),
    )


async def test_ui_empty_workbench_renders_and_route_registered(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)

    # 1. 验证 build_ui(service) 默认可正确注册 "/" 路由
    root_fn = build_ui(service, register_route=True, demo_mode=True)
    assert callable(root_fn)

    # 2. 在隔离 NiceGUI 模拟环境中渲染主页面
    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("autodeme")
        await user.should_see("离线演示模式（FakeRunner）")
        await user.should_see("添加项目目录")
        await user.should_see("尚未接入任何项目目录")
        await user.should_see("⚙ 全局设置")
        await user.should_not_see("📄 工程细节")


async def test_ui_renders_nongit_session_delivery_and_config_dialog(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)

    # 准备非 Git 项目 + 资产
    non_git_dir = tmp_path / "plain_project"
    (non_git_dir / ".codebuddy" / "rules").mkdir(parents=True)
    (non_git_dir / ".codebuddy" / "rules" / "guide.md").write_text(
        "---\ndescription: 非Git项目规约\n---\n保持模块短小。\n",
        encoding="utf-8",
    )
    (non_git_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    proj = await service.register_project(non_git_dir, name="非Git示例项目", template="default_4")
    sess = await service.create_session(
        proj.project_id,
        "新增导出函数",
        "在 app.py 中新增导出函数",
        plan=PlanIR(
            requirement="在 app.py 中新增导出函数",
            target_files=["app.py"],
        ),
    )
    # 执行一轮对话并冻结推进完：需求 -> 方案 -> 实施（demo写文件）-> 自动验收
    await service.run_stage_turn(sess.task_id, "请确认只需要修改 app.py")
    await service.freeze_and_advance(sess.task_id)  # req -> plan
    done_task = await service.freeze_and_advance(
        sess.task_id
    )  # plan -> implement -> verify -> DONE
    assert done_task.backup_dir is not None

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("非Git示例项目")
        await user.should_see("新增导出函数")
        await user.should_see("阶段对话流")
        # 主视图不再常驻「交付与人工授权」，点击 Header「交付」弹窗查看
        await user.should_not_see("交付与人工授权")
        user.find(kind=ui.button, content="交付").click()
        await user.should_see("交付与人工授权")
        await user.should_see("↩ 一键回滚本地备份")
        await user.should_not_see("✔ 仅本地提交")
        await user.should_not_see("↑ 提交并推送远端")
        user.find(kind=ui.button, content="关闭").click()

        # 点击产物卡「JSON」弹窗按钮，验证「自动换行」开关
        user.find(kind=ui.button, content="JSON").click()
        await user.should_see("Plan IR JSON")
        await user.should_see("自动换行")
        user.find(kind=ui.button, content="关闭").click()
        await user.should_see("工程细节抽屉")
        await user.should_see("确定性闸门红绿灯")

        # 点击项目「配置」按钮，验证配置弹窗两张 Tab 与移除项目入口均正常渲染
        user.find("配置").click()
        await user.should_see("资产链接与变更核验")
        await user.should_see("自定义阶段与子代理绑定")
        await user.should_see("一键扫描 .codebuddy/")
        await user.should_see("移除项目")
        await user.should_see("保存项目配置")


async def test_ui_renders_git_session_with_authorized_commit_control(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)

    git_dir = tmp_path / "git_project"
    await _init_git_repo(git_dir)

    proj = await service.register_project(git_dir, name="Git示例仓库", template="default_4")

    # 自定义 4 阶段（需求 -> 实施 -> 验收 -> Git 提交）执行至等待人工授权提交
    git_commit_st = proj.stages[3].model_copy(
        update={
            "id": "git_commit",
            "name": "Git 提交",
            "mode": StageMode.GIT_ACTION,
            "agent_id": "git-committer",
            "allow_skip": True,
        }
    )
    sess = await service.create_session(
        proj.project_id,
        "Git交付会话",
        "新增 hello.py",
        plan=PlanIR(requirement="新增 hello.py", target_files=["hello.py"]),
        stages=[proj.stages[0], proj.stages[2], proj.stages[3], git_commit_st],
    )
    await service.run_stage_turn(sess.task_id, "确认新增 hello.py")
    await_git = await service.freeze_and_advance(sess.task_id)
    assert await_git.worktree_path is not None

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("Git示例仓库")
        await user.should_see("Git交付会话")
        await user.should_see("v1")
        await user.should_see("小修微调")
        await user.should_see("重置本阶段")
        await user.should_not_see("回退重做")
        await user.should_not_see("交付与人工授权区")
        user.find(kind=ui.button, content="交付").click()
        await user.should_see("Commit Message 实时预览")
        await user.should_see("✔ 仅本地提交")
        await user.should_see("↑ 提交并推送远端")
        await user.should_not_see("↩ 一键回滚本地备份")
        await user.should_see("查看改动 Diff")
        # 点击「查看改动 Diff」验证双栏多文件 Diff 弹窗与「自动换行」开关
        user.find(kind=ui.button, content="查看改动 Diff").click()
        await user.should_see("改动 Diff 审阅")
        await user.should_see("自动换行")


async def test_ui_directory_picker_lists_and_opens_from_add_project_dialog(tmp_path: Path) -> None:
    (tmp_path / "alpha_git" / ".git").mkdir(parents=True)
    (tmp_path / "alpha_git" / ".codebuddy").mkdir(parents=True)
    (tmp_path / "beta_plain").mkdir()
    (tmp_path / ".hidden_dir").mkdir()

    visible = list_subdirectories(tmp_path, show_hidden=False)
    assert [(p.name, is_git, has_cb) for p, is_git, has_cb in visible] == [
        ("alpha_git", True, True),
        ("beta_plain", False, False),
    ]
    all_dirs = list_subdirectories(tmp_path, show_hidden=True)
    assert any(p.name == ".hidden_dir" for p, _, _ in all_dirs)

    service = await _make_service(tmp_path)
    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        user.find(kind=ui.button, content="添加项目目录").click()
        await user.should_see("浏览目录")
        user.find(kind=ui.button, content="浏览目录").click()
        await user.should_see("选择要接入的项目目录")
        await user.should_see("选择当前目录")


async def test_ui_quick_session_focus_picker_no_manual_boundaries_and_remove_project(
    tmp_path: Path,
) -> None:
    proj_dir = tmp_path / "ui_quick_proj"
    (proj_dir / "modules" / "order").mkdir(parents=True)
    order_file = proj_dir / "modules" / "order" / "service.py"
    order_file.write_text("ORDER = 1\n", encoding="utf-8")

    # 验证项目内路径列表器可同时列出子目录与文件
    entries = list_project_entries(proj_dir / "modules" / "order")
    assert [(p.name, is_dir) for p, is_dir in entries] == [("service.py", False)]

    service = await _make_service(tmp_path)
    proj = await service.register_project(proj_dir, name="极简工作台项目", template="default_4")

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("极简工作台项目")
        await user.should_see("配置")

        # 1. 点击「新建并行会话」弹出轻量配置窗，再点击「创建并开始」进入工作区
        user.find(kind=ui.button, content="新建并行会话").click()
        await user.should_see("新建运行会话 · 极简工作台项目")
        user.find(kind=ui.button, content="创建并开始").click()
        await user.should_see("新会话")
        await user.should_see("阶段对话流")
        await user.should_see("📎 关联模块/文件（可选，减少 grep）")
        await user.should_see("需求分析代理")
        await user.should_not_see("Rules:")
        await user.should_not_see("Skills:")
        user.find(kind=ui.button, content="会话设置").click()
        await user.should_see("会话设置（仅对当前会话生效）")
        user.find(kind=ui.tab, content="安全边界").click()
        await user.should_see("项目工作区 + 跨平台临时目录；项目外与 .git 自动拦截")
        user.find(kind=ui.button, content="关闭").click()

        # 2. 不再出现手填「允许写入路径白名单」或「禁改路径」输入框
        await user.should_not_see("允许写入路径白名单（逗号分隔）")
        await user.should_not_see("禁改路径（逗号分隔）")

        # 3. 验证打开关联模块选择器弹窗
        user.find(kind=ui.button, content="📎 关联模块/文件（可选，减少 grep）").click()
        await user.should_see("选择关联模块或文件（优先 Read）")
        await user.should_see("modules")
        user.find(kind=ui.button, content="取消").click()

        # 4. 项目配置弹窗不再有重复的「从工作台移除」，改为从左侧项目列表移除
        user.find(kind=ui.button, content="配置").click()
        await user.should_see("项目配置 · 极简工作台项目")
        await user.should_not_see("从工作台移除")
        user.find(kind=ui.button, content="取消").click()

        from nicegui.testing.user_interaction import UserInteraction

        del_btns = sorted(
            (
                b
                for b in user.find(kind=ui.button).elements
                if getattr(b, "_props", {}).get("icon") == "delete_outline"
            ),
            key=lambda b: b.id,
        )
        assert del_btns
        UserInteraction(user, {del_btns[0]}, ui.button).click()
        await user.should_see("不会删除磁盘上的任何项目文件")
        user.find(kind=ui.button, content="确认移除").click()
        await user.should_see("尚未接入任何项目目录")

    assert await service.list_projects() == []
    assert await service.list_sessions(proj.project_id) == []
    assert proj_dir.exists() and order_file.exists()
    assert order_file.read_text(encoding="utf-8") == "ORDER = 1\n"


async def test_ui_two_step_import_wizard_git_tab_and_commit_draft(tmp_path: Path) -> None:
    git_dir = tmp_path / "wizard_ui_git"
    await _init_git_repo(git_dir)
    service = await _make_service(tmp_path)

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        user.find(kind=ui.button, content="添加项目目录").click()
        await user.should_see("导入项目向导")
        await user.should_see("Step 1 / 2")
        await user.should_see("探测并下一步")

        # 模拟通过「浏览目录」选中 git_dir（默认不暴露手输路径框）
        from unittest.mock import patch

        with patch(
            "autodeme.ui.components.sidebar.open_directory_picker",
            side_effect=lambda **kwargs: kwargs["on_select"](git_dir),
        ):
            user.find(kind=ui.button, content="浏览目录").click()
        await user.should_see(str(git_dir))
        user.find(kind=ui.button, content="探测并下一步").click()
        await user.should_see("Step 2 / 2")
        await user.should_see("Git 分支命名与 Commit 规范")
        await user.should_see("example-task")
        await user.should_not_see("默认分支策略")
        await user.should_not_see("默认基线分支")
        await user.should_see("确认导入项目")

    # 预置一个带目标分支与 Commit 草稿的会话，验证配置弹窗 Git 规范 Tab 与顶部徽标弹窗
    proj = await service.register_project(git_dir, name="Git规范UI项目", template="default_4")
    sess = await service.create_session(
        proj.project_id,
        "新会话",
        "新增优惠券审批",
        plan=PlanIR(requirement="新增优惠券审批", target_files=["coupon.py"]),
        stages=list(proj.stages),
    )
    sess = await service.generate_session_metadata(sess.task_id, "新增优惠券审批")
    assert sess.commit_draft
    assert sess.target_branch

    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see(f"🌱 {sess.target_branch}")

        # 点击会话顶部分支徽标 -> 打开统一「会话设置」的分支与隔离 Tab
        user.find(kind=ui.badge, content=f"🌱 {sess.target_branch}").click()
        await user.should_see("会话设置（仅对当前会话生效）")
        await user.should_see("分支策略")
        await user.should_see("基线分支")
        await user.should_see("目标新分支名")
        user.find(kind=ui.button, content="关闭").click()

        # 打开项目配置弹窗，验证 Tab 3 Git 规范不再展示默认分支策略/基线分支
        user.find("配置").click()
        await user.should_see("Git 规范")
        user.find(kind=ui.tab, content="Git 规范").click()
        await user.should_see("分支命名与 Commit 提交规范")
        await user.should_see("example-task")
        await user.should_not_see("默认分支策略")
        await user.should_not_see("默认基线分支")


async def test_ui_renders_paused_resume_revision_patch_and_rewind_controls(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)
    git_dir = tmp_path / "paused_ui_git"
    await _init_git_repo(git_dir)

    proj = await service.register_project(git_dir, name="暂停恢复UI项目", template="default_4")
    git_commit_st = proj.stages[3].model_copy(
        update={
            "id": "git_commit",
            "name": "Git 提交",
            "mode": StageMode.GIT_ACTION,
            "agent_id": "git-committer",
            "allow_skip": True,
        }
    )
    sess = await service.create_session(
        proj.project_id,
        "生命周期控制会话",
        "新增 demo.py",
        plan=PlanIR(requirement="新增 demo.py", target_files=["demo.py"]),
        stages=[proj.stages[0], proj.stages[2], proj.stages[3], git_commit_st],
    )
    await service.run_stage_turn(sess.task_id, "确认新增 demo.py")
    await service.freeze_and_advance(sess.task_id)
    paused = await service.pause_session(sess.task_id, reason="手动暂停检查UI")
    assert paused.status.value == "paused"

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_see("已暂停")
        await user.should_see("v1")
        await user.should_see("继续恢复")
        await user.should_see("小修微调")
        await user.should_see("重置本阶段")
        await user.should_not_see("回退重做")
        user.find(kind=ui.button, content="交付").click()
        await user.should_see("✔ 仅本地提交")
        await user.should_see("↑ 提交并推送远端")
        user.find(kind=ui.button, content="关闭").click()

        # 点击已完成阶段 chip「1. 需求对齐」切换至历史阶段只读回看视图
        user.find(kind=ui.chip, content="1. 需求对齐").click()
        await user.should_see("正在回看历史阶段「需求对齐」· 已冻结（只读）")
        await user.should_see("阶段对话流 · 需求对齐")
        await user.should_see("回退至此阶段重做")
        await user.should_see("回到当前阶段")
        assert not any(
            "确认并冻结" in str(getattr(b, "_props", {}).get("label", ""))
            for b in user.find(kind=ui.button).elements
        )
        await user.should_not_see(kind=ui.textarea)

        # 点击「回到当前阶段」切回当前执行阶段
        user.find(kind=ui.button, content="回到当前阶段").click()
        await user.should_not_see("正在回看历史阶段「需求对齐」· 已冻结（只读）")
        await user.should_see("重置本阶段")


async def test_ui_db_profile_tab_and_session_badge(tmp_path: Path) -> None:
    from autodeme.db.spec import DbAccessMode, DbDialect, DbEnvTier, DbProfile

    service = await _make_service(tmp_path)
    proj_dir = tmp_path / "db_ui_proj"
    proj_dir.mkdir()
    proj = await service.register_project(proj_dir, name="DB工作台项目", template="default_4")
    await service.create_session(proj.project_id, title="默认无DB会话")

    # 1. 项目未配置 db_profiles 时，顶栏不渲染 DB 徽标
    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_not_see("DB: 未连接")
        user.find(kind=ui.button, content="配置").click()
        await user.should_see("数据库环境")
        user.find(kind=ui.tab, content="数据库环境").click()
        await user.should_see("新增 / 更新只读数据库环境")

    # 2. 配置一个只读 DB 环境后，顶栏出现可点击的 DB 徽标与会话级切换弹窗
    await service.save_db_profile(
        proj.project_id,
        DbProfile(
            profile_id="dev-ro",
            label="开发只读库",
            dialect=DbDialect.SQLITE,
            env_tier=DbEnvTier.DEV,
            database=str(tmp_path / "dummy.sqlite3"),
            secret_ref="vault:db-ui:dev-ro",
            default_mode=DbAccessMode.SCHEMA_ONLY,
            max_mode=DbAccessMode.READONLY_ROWS,
            confirmed_readonly=True,
        ),
    )
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        await user.should_not_see("DB: 未连接")
        user.find(kind=ui.button, content="会话设置").click()
        await user.should_see("会话设置（仅对当前会话生效）")
        user.find(kind=ui.tab, content="数据库").click()
        await user.should_see("不会反向修改项目默认配置")


async def test_ui_e2e_and_auth_config_tab(tmp_path: Path) -> None:
    service = await _make_service(tmp_path)
    proj_dir = tmp_path / "e2e_tab_proj"
    proj_dir.mkdir()
    proj = await service.register_project(proj_dir, name="E2E配置Tab项目", template="default_4")
    await service.create_session(proj.project_id, title="默认会话")

    core.script_mode = False
    async with user_simulation(
        root=build_ui(service, register_route=False, demo_mode=True)
    ) as user:
        await user.open("/")
        user.find(kind=ui.button, content="配置").click()
        await user.should_see("自定义阶段与子代理绑定")
        # E2E 与认证 Tab 当前默认隐藏
        await user.should_not_see("E2E 与认证")
