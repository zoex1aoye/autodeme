"""项目配置弹窗：Tab 1 资产链接与变更核验，Tab 2 自定义阶段与子代理/渐进式绑定。"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from nicegui import ui

from autodeme.assets.git_conventions import (
    DEFAULT_BRANCH_TEMPLATE,
    render_branch_name,
    render_commit_message,
)
from autodeme.assets.presets import get_stage_template, list_preset_agents
from autodeme.assets.resolver import scan_project_assets
from autodeme.db.spec import DbAccessMode, DbDialect, DbEnvTier, DbProfile
from autodeme.e2e.loopback import NetworkExposurePolicy
from autodeme.e2e.spec import (
    AuthProfile,
    HealthCheckSpec,
    RuntimeMode,
    RuntimeTarget,
    ServiceSpec,
)
from autodeme.models import (
    AssetBinding,
    AssetGitReport,
    AssetKind,
    AssetLink,
    GitConventionConfig,
    LoadStrategy,
    ProjectConfig,
    ReferenceRepo,
    StageDefinition,
    StageMode,
)
from autodeme.ui.components.path_picker import open_local_path_picker
from autodeme.ui.state import (
    ASSET_KIND_LABELS,
    GIT_STATE_META,
    LOAD_STRATEGY_LABELS,
    STAGE_MODE_DEFAULT_TOOLS,
    STAGE_MODE_LABELS,
    WorkbenchState,
)
from autodeme.workflow.machine import OrchestratorService


def _open_diff_dialog(title: str, report: AssetGitReport) -> None:
    """弹窗展示单条资产的 Git / 本地 difflib Diff 与附加核验详情。"""
    with ui.dialog() as dlg, ui.card().classes("w-[820px] max-w-[92vw]"):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label(f"资产差异预览 · {title}").classes("text-subtitle1 font-semibold")
            ui.button(icon="close", on_click=dlg.close).props("flat round dense")

        label, color = GIT_STATE_META.get(report.state, (report.state.value, "grey"))
        with ui.row().classes("items-center gap-2 text-caption text-grey-7"):
            ui.badge(label, color=color)
            ui.label(f"路径: {report.rel_path}")
            if report.baseline_commit:
                ui.label(f"基线 Commit: {report.baseline_commit[:8]}")
            if report.head_commit:
                ui.label(f"HEAD: {report.head_commit[:8]}")

        if report.error:
            ui.label(f"核验错误: {report.error}").classes(
                "text-negative bg-red-1 q-pa-sm rounded w-full"
            )
        if report.commits_ahead:
            ui.label("领先基线的提交记录:").classes("text-caption font-medium q-mt-xs")
            ui.code("\n".join(report.commits_ahead), language="text").classes("w-full max-h-32")

        diff_text = report.diff_preview.strip()
        if diff_text:
            ui.code(diff_text, language="diff").classes("w-full max-h-[55vh] overflow-auto")
        else:
            ui.label("当前资产与锁定基线之间无文本差异。").classes("text-grey-7 q-py-md")

        with ui.row().classes("w-full justify-end q-mt-sm"):
            ui.button("关闭", on_click=dlg.close).props("flat")
    dlg.open()


def open_delete_project_confirm_dialog(
    service: OrchestratorService,
    state: WorkbenchState,
    project: ProjectConfig,
    *,
    on_deleted: Callable[[], Awaitable[None]],
    parent_dialog: ui.dialog | None = None,
) -> None:
    """弹出移除项目二次确认框：仅移除工作台配置与账本，绝对不删除磁盘上的用户项目源码。"""
    with (
        ui.dialog() as confirm_dlg,
        ui.card().style("width: min(500px, 94vw); max-width: 94vw;").classes("q-pa-md"),
    ):
        with ui.row().classes("w-full items-center gap-2 no-wrap"):
            ui.icon("warning_amber", color="negative", size="28px")
            ui.label(f"移除项目 · {project.name}").classes("text-h6 font-semibold truncate flex-1")

        ui.label(
            "仅从 autodeme 工作台移除项目配置与会话账本，不会删除磁盘上的任何项目文件。"
        ).classes("text-body2 text-grey-9 q-mt-xs")

        ui.label(f"项目目录（保持原样）：{project.root_path}").classes(
            "text-caption font-mono text-grey-7 bg-grey-2 q-pa-xs rounded break-all w-full q-mt-xs"
        )

        with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
            ui.button("取消", on_click=confirm_dlg.close).props("flat")

            async def _confirm_delete() -> None:
                try:
                    await service.delete_project(project.project_id)
                    state.asset_reports.pop(project.project_id, None)
                    if state.selected_project_id == project.project_id:
                        state.selected_project_id = None
                        state.selected_task_id = None
                    confirm_dlg.close()
                    if parent_dialog is not None:
                        parent_dialog.close()
                    await on_deleted()
                    ui.notify(
                        f"已从工作台移除项目「{project.name}」（磁盘源码未受影响）",
                        type="positive",
                    )
                except Exception as exc:
                    ui.notify(f"移除项目失败: {exc}", type="negative")

            ui.button("确认移除", icon="delete_outline", on_click=_confirm_delete).props(
                "unelevated color=negative"
            )

    confirm_dlg.open()


async def open_project_config_dialog(
    service: OrchestratorService,
    state: WorkbenchState,
    project_id: str,
    *,
    on_saved: Callable[[], Awaitable[None]],
    on_deleted: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """打开指定项目的 `⚙ 配置` 弹窗（草稿态编辑，点击保存后写入账本）。"""
    try:
        project = await service.get_project(project_id)
    except Exception as exc:
        ui.notify(f"加载项目配置失败: {exc}", type="negative")
        return

    # 独立草稿副本，避免未保存时污染原对象
    draft_links: list[AssetLink] = [link.model_copy(deep=True) for link in project.asset_links]
    draft_stages: list[StageDefinition] = [s.model_copy(deep=True) for s in project.stages]
    draft_env: dict[str, str] = dict(project.env_overrides)
    draft_git: GitConventionConfig = project.git_conventions.model_copy(deep=True)
    draft_allowed_types_text = {"value": ", ".join(draft_git.allowed_types)}
    draft_acceptance_text = {"value": "\n".join(project.acceptance_commands)}
    draft_db_profiles: list[DbProfile] = [p.model_copy(deep=True) for p in project.db_profiles]
    draft_runtime_targets: list[RuntimeTarget] = [
        t.model_copy(deep=True) for t in project.runtime_targets
    ]
    draft_auth_profiles: list[AuthProfile] = [
        a.model_copy(deep=True) for a in project.auth_profiles
    ]
    draft_ref_repos: list[ReferenceRepo] = [
        r.model_copy(deep=True) for r in project.reference_repos
    ]

    # 首次打开若暂无缓存，拉一次核验报告
    if project_id not in state.asset_reports:
        try:
            state.asset_reports[project_id] = await service.verify_project_assets(project_id)
        except Exception:
            state.asset_reports[project_id] = []

    preset_agents = list_preset_agents()
    preset_agent_options = {a.id: f"{a.id} · {a.description[:28]}" for a in preset_agents}

    def _build_draft_config() -> ProjectConfig:
        cleaned_env = {k: v.strip() for k, v in draft_env.items() if v.strip()}
        parsed_types = [
            t.strip() for t in draft_allowed_types_text["value"].split(",") if t.strip()
        ] or ["feat", "fix", "refactor", "docs", "test", "chore"]
        cleaned_git = draft_git.model_copy(
            update={
                "branch_template": draft_git.branch_template.strip() or DEFAULT_BRANCH_TEMPLATE,
                "commit_template": draft_git.commit_template.strip()
                or "{type}({scope}): {subject}",
                "allowed_types": parsed_types,
            }
        )
        parsed_acceptance = [
            line.strip() for line in draft_acceptance_text["value"].splitlines() if line.strip()
        ]
        return project.model_copy(
            update={
                "asset_links": [link.model_copy(deep=True) for link in draft_links],
                "stages": [s.model_copy(deep=True) for s in draft_stages],
                "acceptance_commands": parsed_acceptance,
                "db_profiles": [p.model_copy(deep=True) for p in draft_db_profiles],
                "runtime_targets": [t.model_copy(deep=True) for t in draft_runtime_targets],
                "auth_profiles": [a.model_copy(deep=True) for a in draft_auth_profiles],
                "reference_repos": [r.model_copy(deep=True) for r in draft_ref_repos],
                "git_conventions": cleaned_git,
                "env_overrides": cleaned_env,
            }
        )

    with (
        ui.dialog() as dlg,
        ui.card()
        .style(
            "width: min(960px, 95vw); max-width: 95vw; height: min(86vh, 820px); max-height: 90vh;"
        )
        .classes("flex flex-col no-wrap overflow-hidden q-pa-md"),
    ):
        # 弹窗头部（固定不压缩）
        with ui.column().classes("w-full gap-1 shrink-0"):
            with ui.row().classes("w-full items-start justify-between no-wrap gap-2"):
                with ui.column().classes("gap-0 min-w-0 flex-1"):
                    with ui.row().classes("items-center gap-2 flex-wrap"):
                        ui.icon("settings", color="primary").classes("text-h6")
                        ui.label(f"项目配置 · {project.name}").classes(
                            "text-h6 font-semibold break-all"
                        )
                        ui.badge(
                            "Git 仓库" if project.is_git_repo else "非 Git 目录",
                            color="teal-7" if project.is_git_repo else "blue-grey-6",
                        )
                    ui.label(project.root_path).classes(
                        "text-caption text-grey-7 font-mono break-all w-full"
                    )
                ui.button(icon="close", on_click=dlg.close).props("flat round dense").classes(
                    "shrink-0"
                )

            ui.separator()

            with ui.tabs().classes("w-full") as tabs:
                tab_assets = ui.tab("assets", label="资产链接与变更核验", icon="link")
                tab_stages = ui.tab("stages", label="自定义阶段与子代理绑定", icon="account_tree")
                tab_git = ui.tab("git", label="Git 规范", icon="merge_type")
                tab_db = ui.tab("db", label="数据库环境", icon="storage")
                tab_e2e = ui.tab("e2e", label="E2E 与认证", icon="verified")
                tab_e2e.set_visibility(False)
                tab_refs = ui.tab("refs", label="参考仓库", icon="library_books")

        # ------------------------------------------------------------------
        # Tab 1: 资产链接与变更核验
        # ------------------------------------------------------------------
        assets_container: ui.column
        stages_container: ui.column

        @ui.refreshable
        def render_assets_list() -> None:
            reports = state.asset_reports.get(project_id, [])
            report_map = {r.id: r for r in reports}

            if not draft_links:
                ui.label(
                    "暂无链接资产。可点击「一键扫描 .codebuddy/」自动导入，或在上方手动添加。"
                ).classes("text-grey-7 q-pa-md text-center w-full border rounded")
                return

            with ui.column().classes("w-full gap-2"):
                for idx, link in enumerate(draft_links):
                    rep = report_map.get(link.id)
                    with ui.row().classes(
                        "w-full items-center justify-between flex-wrap gap-2 "
                        "min-w-0 q-px-sm q-py-xs rounded bg-grey-1"
                    ):
                        with ui.column().classes("gap-0 min-w-0 flex-1"):
                            with ui.row().classes("items-center gap-2 flex-wrap min-w-0"):
                                ui.badge(link.kind.value.upper(), color="blue-grey-7")
                                ui.label(Path(link.rel_path).name or link.rel_path).classes(
                                    "font-medium text-body2 break-all"
                                )
                                if rep is not None:
                                    s_label, s_color = GIT_STATE_META.get(
                                        rep.state, (rep.state.value, "grey")
                                    )
                                    ui.badge(s_label, color=s_color)
                                else:
                                    ui.badge("待核验", color="grey-6")
                            ui.label(link.rel_path).classes(
                                "text-caption text-grey-7 font-mono break-all"
                            )
                            if rep and rep.error:
                                ui.label(rep.error).classes("text-caption text-negative break-all")

                        with ui.row().classes("items-center gap-1 flex-wrap shrink-0"):

                            def _on_diff(
                                r: AssetGitReport | None = rep, aid: str = link.id
                            ) -> None:
                                if r is None:
                                    ui.notify("请先点击「立即核验」获取资产状态", type="info")
                                    return
                                _open_diff_dialog(aid, r)

                            ui.button("查看 Diff", icon="difference", on_click=_on_diff).props(
                                "flat dense size=sm"
                            )

                            async def _on_rebaseline(aid: str = link.id) -> None:
                                try:
                                    # 先落盘当前草稿链接，避免新添加的链接在账本中尚不存在
                                    await service.update_project_config(_build_draft_config())
                                    new_link = await service.refresh_asset_baseline(project_id, aid)
                                    for i, item in enumerate(draft_links):
                                        if item.id == aid:
                                            draft_links[i] = new_link.model_copy(deep=True)
                                            break
                                    state.asset_reports[
                                        project_id
                                    ] = await service.verify_project_assets(project_id)
                                    render_assets_list.refresh()
                                    ui.notify(f"已重新锁定资产基线: {aid}", type="positive")
                                except Exception as exc:
                                    ui.notify(f"刷新基线失败: {exc}", type="negative")

                            ui.button(
                                "重新锁定基线", icon="lock_reset", on_click=_on_rebaseline
                            ).props("flat dense size=sm color=primary")

                            def _on_remove(remove_idx: int = idx) -> None:
                                removed = draft_links.pop(remove_idx)
                                # 同步清理阶段中引用到该资产的绑定
                                for st in draft_stages:
                                    st.rule_bindings = [
                                        b for b in st.rule_bindings if b.asset_id != removed.id
                                    ]
                                    st.skill_bindings = [
                                        b for b in st.skill_bindings if b.asset_id != removed.id
                                    ]
                                render_assets_list.refresh()
                                render_stages_editor.refresh()

                            ui.button(icon="delete", on_click=_on_remove).props(
                                "flat round dense size=sm color=negative"
                            )

        # ------------------------------------------------------------------
        # Tab 2: 自定义阶段与子代理绑定
        # ------------------------------------------------------------------
        @ui.refreshable
        def render_stages_editor() -> None:
            rule_links = [item for item in draft_links if item.kind == AssetKind.RULE]
            cb_rule_links = [
                item
                for item in rule_links
                if ".codebuddy/rules/" in item.rel_path.replace("\\", "/")
            ]
            effective_rule_links = cb_rule_links if cb_rule_links else rule_links
            skill_links = [item for item in draft_links if item.kind == AssetKind.SKILL]
            project_agent_links = [item for item in draft_links if item.kind == AssetKind.AGENT]
            rule_options = {
                item.id: (Path(item.rel_path).name or item.rel_path)
                for item in effective_rule_links
            }
            skill_options = {
                item.id: (
                    Path(item.rel_path).parent.name
                    if Path(item.rel_path).name == "SKILL.md"
                    else Path(item.rel_path).name
                )
                for item in skill_links
            }
            project_agent_options = {
                item.id: (Path(item.rel_path).name or item.rel_path) for item in project_agent_links
            }

            if not draft_stages:
                ui.label("阶段列表不能为空，请新增阶段或套用模板。").classes(
                    "text-negative q-pa-md"
                )
                return

            with ui.column().classes("w-full gap-3"):
                for idx, stage in enumerate(draft_stages):
                    is_default_stage = stage.id in {"req", "plan", "implement", "verify"}
                    with (
                        ui.card().props("flat bordered").classes("w-full q-pa-md bg-grey-1 min-w-0")
                    ):
                        # 阶段标题行与排序操作
                        if is_default_stage:
                            mode_label = STAGE_MODE_LABELS.get(stage.mode, stage.mode.value)
                            src_label = "预设" if stage.agent_source == "preset" else "项目"
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 flex-wrap min-w-0"
                            ):
                                with ui.row().classes(
                                    "items-center gap-2 flex-1 flex-wrap min-w-0"
                                ):
                                    ui.badge(f"#{idx + 1}", color="primary")
                                    ui.label(stage.name).classes("text-subtitle2 font-semibold")
                                    ui.badge(mode_label, color="indigo-6").props("outline")
                                    ui.label(f"{src_label}：{stage.agent_id}").classes(
                                        "text-caption text-grey-7 font-mono"
                                    )
                                ui.badge("内置锁定", color="blue-grey-5").props("outline")
                        else:
                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 flex-wrap min-w-0"
                            ):
                                with ui.row().classes(
                                    "items-center gap-2 flex-1 flex-wrap min-w-0"
                                ):
                                    ui.badge(f"#{idx + 1}", color="primary")
                                    name_in = (
                                        ui.input(
                                            label="阶段名称",
                                            value=stage.name,
                                        )
                                        .props("dense outlined")
                                        .classes("w-44 min-w-0")
                                    )
                                    name_in.on_value_change(
                                        lambda e, s=stage: setattr(
                                            s, "name", str(e.value or "").strip()
                                        )
                                    )

                                with ui.row().classes("items-center gap-1 shrink-0"):

                                    def _move_up(i: int = idx) -> None:
                                        if i > 0:
                                            draft_stages[i - 1], draft_stages[i] = (
                                                draft_stages[i],
                                                draft_stages[i - 1],
                                            )
                                            render_stages_editor.refresh()

                                    def _move_down(i: int = idx) -> None:
                                        if i < len(draft_stages) - 1:
                                            draft_stages[i + 1], draft_stages[i] = (
                                                draft_stages[i],
                                                draft_stages[i + 1],
                                            )
                                            render_stages_editor.refresh()

                                    def _delete_stage(i: int = idx) -> None:
                                        if len(draft_stages) <= 1:
                                            ui.notify("至少需要保留 1 个工作流阶段", type="warning")
                                            return
                                        draft_stages.pop(i)
                                        render_stages_editor.refresh()

                                    ui.button(icon="arrow_upward", on_click=_move_up).props(
                                        "flat round dense size=sm"
                                    ).set_enabled(idx > 0)
                                    ui.button(icon="arrow_downward", on_click=_move_down).props(
                                        "flat round dense size=sm"
                                    ).set_enabled(idx < len(draft_stages) - 1)
                                    ui.button(icon="delete", on_click=_delete_stage).props(
                                        "flat round dense size=sm color=negative"
                                    )

                            # 模式、允许跳过、子代理来源与具体子代理（仅自定义阶段可编辑）
                            with ui.row().classes(
                                "w-full items-center gap-3 flex-wrap min-w-0 q-mt-xs"
                            ):
                                mode_options = {
                                    m.value: lbl for m, lbl in STAGE_MODE_LABELS.items()
                                }

                                def _on_mode_change(e, s: StageDefinition = stage) -> None:
                                    new_mode = StageMode(str(e.value))
                                    s.mode = new_mode
                                    tools, allowed, disallowed, perm = STAGE_MODE_DEFAULT_TOOLS[
                                        new_mode
                                    ]
                                    s.tools = list(tools)
                                    s.allowed_tools = list(allowed)
                                    s.disallowed_tools = list(disallowed)
                                    s.permission_mode = perm

                                ui.select(
                                    options=mode_options,
                                    value=stage.mode.value,
                                    label="阶段模式",
                                    on_change=_on_mode_change,
                                ).props("dense outlined").classes("w-52")

                                source_options = {
                                    "preset": "系统预设子代理",
                                    "project": "项目 .codebuddy/agents",
                                }

                                def _on_source_change(e, s: StageDefinition = stage) -> None:
                                    new_src = "project" if e.value == "project" else "preset"
                                    s.agent_source = new_src
                                    if new_src == "preset":
                                        if s.agent_id not in preset_agent_options:
                                            s.agent_id = next(iter(preset_agent_options))
                                    elif project_agent_options:
                                        if s.agent_id not in project_agent_options:
                                            s.agent_id = next(iter(project_agent_options))
                                    else:
                                        s.agent_id = ""
                                    render_stages_editor.refresh()

                                ui.select(
                                    options=source_options,
                                    value=stage.agent_source,
                                    label="子代理来源",
                                    on_change=_on_source_change,
                                ).props("dense outlined").classes("w-48")

                                if stage.agent_source == "preset":
                                    valid_agent = (
                                        stage.agent_id
                                        if stage.agent_id in preset_agent_options
                                        else next(iter(preset_agent_options))
                                    )
                                    stage.agent_id = valid_agent
                                    ui.select(
                                        options=preset_agent_options,
                                        value=valid_agent,
                                        label="子代理",
                                        on_change=lambda e, s=stage: setattr(
                                            s, "agent_id", str(e.value)
                                        ),
                                    ).props("dense outlined").classes("w-64")
                                else:
                                    if project_agent_options:
                                        valid_proj_agent = (
                                            stage.agent_id
                                            if stage.agent_id in project_agent_options
                                            else next(iter(project_agent_options))
                                        )
                                        stage.agent_id = valid_proj_agent
                                        ui.select(
                                            options=project_agent_options,
                                            value=valid_proj_agent,
                                            label="项目子代理",
                                            on_change=lambda e, s=stage: setattr(
                                                s, "agent_id", str(e.value)
                                            ),
                                        ).props("dense outlined").classes("w-64")
                                    else:
                                        ui.label(
                                            "项目暂未添加 Agent 资产（请先在 Tab 1 扫描）"
                                        ).classes("text-caption text-orange-9")

                                ui.switch(
                                    "允许跳过",
                                    value=stage.allow_skip,
                                    on_change=lambda e, s=stage: setattr(
                                        s, "allow_skip", bool(e.value)
                                    ),
                                ).props("dense")

                        # Rules 与 Skills 多选绑定 + 每条渐进式加载策略
                        strategy_options = {k.value: v for k, v in LOAD_STRATEGY_LABELS.items()}
                        with ui.row().classes("w-full gap-4 flex-wrap min-w-0 q-mt-xs"):
                            # Rules 绑定区
                            with ui.column().classes("flex-1 min-w-[240px] gap-1"):
                                current_rule_ids = [
                                    b.asset_id
                                    for b in stage.rule_bindings
                                    if b.asset_id in rule_options
                                ]

                                def _on_rules_change(e, s: StageDefinition = stage) -> None:
                                    selected = list(e.value or [])
                                    existing = {b.asset_id: b for b in s.rule_bindings}
                                    s.rule_bindings = [
                                        existing.get(aid, AssetBinding(asset_id=aid))
                                        for aid in selected
                                    ]
                                    render_stages_editor.refresh()

                                ui.select(
                                    options=rule_options,
                                    value=current_rule_ids,
                                    label=f"绑定 Rules（可选 {len(rule_options)} 项）",
                                    multiple=True,
                                    on_change=_on_rules_change,
                                ).props("dense outlined use-chips").classes("w-full")

                                for binding in stage.rule_bindings:
                                    if binding.asset_id not in rule_options:
                                        continue
                                    with ui.row().classes(
                                        "w-full items-center gap-2 pl-2 flex-wrap min-w-0"
                                    ):
                                        ui.label(binding.asset_id).classes(
                                            "text-caption font-mono flex-1 min-w-0 truncate"
                                        )
                                        ui.select(
                                            options=strategy_options,
                                            value=binding.load_strategy.value,
                                            on_change=lambda e, b=binding: setattr(
                                                b, "load_strategy", LoadStrategy(str(e.value))
                                            ),
                                        ).props("dense outlined").classes("w-44")

                            # Skills 绑定区
                            with ui.column().classes("flex-1 min-w-[240px] gap-1"):
                                current_skill_ids = [
                                    b.asset_id
                                    for b in stage.skill_bindings
                                    if b.asset_id in skill_options
                                ]

                                def _on_skills_change(e, s: StageDefinition = stage) -> None:
                                    selected = list(e.value or [])
                                    existing = {b.asset_id: b for b in s.skill_bindings}
                                    s.skill_bindings = [
                                        existing.get(aid, AssetBinding(asset_id=aid))
                                        for aid in selected
                                    ]
                                    render_stages_editor.refresh()

                                ui.select(
                                    options=skill_options,
                                    value=current_skill_ids,
                                    label=f"绑定 Skills（可选 {len(skill_options)} 项）",
                                    multiple=True,
                                    on_change=_on_skills_change,
                                ).props("dense outlined use-chips").classes("w-full")

                                for binding in stage.skill_bindings:
                                    if binding.asset_id not in skill_options:
                                        continue
                                    with ui.row().classes(
                                        "w-full items-center gap-2 pl-2 flex-wrap min-w-0"
                                    ):
                                        ui.label(binding.asset_id).classes(
                                            "text-caption font-mono flex-1 min-w-0 truncate"
                                        )
                                        ui.select(
                                            options=strategy_options,
                                            value=binding.load_strategy.value,
                                            on_change=lambda e, b=binding: setattr(
                                                b, "load_strategy", LoadStrategy(str(e.value))
                                            ),
                                        ).props("dense outlined").classes("w-44")

        with (
            ui.column().classes("flex-1 min-h-0 overflow-y-auto w-full"),
            ui.tab_panels(tabs, value=tab_assets).classes("w-full bg-transparent"),
        ):
            # Panel 1: 资产链接与变更核验
            with ui.tab_panel(tab_assets).classes("q-pa-sm"):
                with ui.row().classes("w-full items-center justify-between gap-2 wrap q-mb-sm"):
                    with ui.row().classes("items-center gap-2"):

                        async def _on_scan_codebuddy() -> None:
                            try:
                                scanned = scan_project_assets(project.root_path)
                                existing_paths = {item.rel_path for item in draft_links}
                                existing_ids = {item.id for item in draft_links}
                                added = 0
                                for item in scanned:
                                    if item.rel_path in existing_paths:
                                        continue
                                    aid = item.id
                                    suffix = 2
                                    while aid in existing_ids:
                                        aid = f"{item.id}-{suffix}"
                                        suffix += 1
                                    draft_links.append(item.model_copy(update={"id": aid}))
                                    existing_paths.add(item.rel_path)
                                    existing_ids.add(aid)
                                    added += 1

                                await service.update_project_config(_build_draft_config())
                                state.asset_reports[
                                    project_id
                                ] = await service.verify_project_assets(project_id)
                                render_assets_list.refresh()
                                render_stages_editor.refresh()
                                ui.notify(
                                    f"扫描完成：发现 {len(scanned)} 项，新增 {added} 项资产",
                                    type="positive",
                                )
                            except Exception as exc:
                                ui.notify(f"扫描 .codebuddy/ 失败: {exc}", type="negative")

                        ui.button(
                            "一键扫描 .codebuddy/",
                            icon="radar",
                            on_click=_on_scan_codebuddy,
                        ).props("unelevated color=primary size=sm")

                        async def _on_verify_now() -> None:
                            try:
                                await service.update_project_config(_build_draft_config())
                                state.asset_reports[
                                    project_id
                                ] = await service.verify_project_assets(project_id)
                                render_assets_list.refresh()
                                ui.notify("资产核验完成", type="positive")
                            except Exception as exc:
                                ui.notify(f"资产核验失败: {exc}", type="negative")

                        ui.button(
                            "立即核验",
                            icon="verified_user",
                            on_click=_on_verify_now,
                        ).props("outline color=primary size=sm")

                # 手动添加链接表单
                with ui.card().props("flat bordered").classes("w-full q-pa-sm q-mb-md"):
                    ui.label("手动添加项目内资产链接").classes("text-caption font-medium q-mb-xs")
                    with ui.row().classes("w-full items-center gap-2 wrap"):
                        kind_sel = (
                            ui.select(
                                options={
                                    AssetKind.RULE.value: ASSET_KIND_LABELS[AssetKind.RULE],
                                    AssetKind.SKILL.value: ASSET_KIND_LABELS[AssetKind.SKILL],
                                    AssetKind.AGENT.value: ASSET_KIND_LABELS[AssetKind.AGENT],
                                },
                                value=AssetKind.RULE.value,
                                label="资产类型",
                            )
                            .props("dense outlined")
                            .classes("w-40")
                        )
                        rel_val = {"value": ""}
                        rel_lbl = ui.label("").classes(
                            "flex-1 min-w-[200px] text-caption font-mono text-grey-9 truncate"
                        )
                        rel_lbl.set_visibility(False)

                        def _set_rel_path(val: str) -> None:
                            cleaned = val.strip()
                            rel_val["value"] = cleaned
                            if cleaned:
                                rel_lbl.text = cleaned
                                rel_lbl.set_visibility(True)
                                add_link_btn.enable()
                            else:
                                rel_lbl.text = ""
                                rel_lbl.set_visibility(False)
                                add_link_btn.disable()

                        def _pick_asset_path() -> None:
                            proj_root = Path(project.root_path).resolve(strict=False)

                            def _on_picked(chosen: Path) -> None:
                                try:
                                    rel = chosen.relative_to(proj_root).as_posix()
                                    _set_rel_path(rel)
                                except ValueError:
                                    ui.notify(
                                        "请选择当前项目根目录内的文件或目录",
                                        type="warning",
                                    )

                            open_local_path_picker(
                                title="选择项目内 Rule / Skill / Agent 文件",
                                start_dir=proj_root,
                                root_limit=proj_root,
                                allow_files=True,
                                on_select=_on_picked,
                            )

                        ui.button(
                            "浏览目录",
                            icon="folder_open",
                            on_click=_pick_asset_path,
                        ).props("outline dense color=primary size=sm")
                        id_in = ui.input(label="ID（自动）")
                        id_in.set_visibility(False)

                        def _on_add_link() -> None:
                            rel_path = rel_val["value"].strip()
                            if not rel_path:
                                ui.notify("请先通过「浏览目录」选取项目内路径", type="warning")
                                return
                            kind = AssetKind(str(kind_sel.value))
                            raw_id = str(id_in.value or "").strip()
                            stem = Path(rel_path).stem or uuid.uuid4().hex[:6]
                            base_id = raw_id or f"{kind.value}:{stem}"
                            existing_ids = {item.id for item in draft_links}
                            final_id = base_id
                            idx_suffix = 2
                            while final_id in existing_ids:
                                final_id = f"{base_id}-{idx_suffix}"
                                idx_suffix += 1
                            draft_links.append(AssetLink(id=final_id, kind=kind, rel_path=rel_path))
                            _set_rel_path("")
                            id_in.value = ""
                            render_assets_list.refresh()
                            render_stages_editor.refresh()
                            ui.notify(f"已添加到列表: {Path(rel_path).name}", type="info")

                        add_link_btn = ui.button(
                            "添加到列表", icon="add", on_click=_on_add_link
                        ).props("outline dense color=primary size=sm")
                        add_link_btn.disable()

                assets_container = ui.column().classes("w-full")
                with assets_container:
                    render_assets_list()

                # 默认 SDK 端点选择（集中由全局设置维护，此处不再重复手填）
                ui.separator().classes("q-my-md")
                global_eps = await service.list_endpoint_profiles()
                ep_opts: dict[str, str] = {"__global__": "跟随全局默认端点"}
                for gep in global_eps:
                    ep_opts[gep.endpoint_id] = f"{gep.name} ({gep.internet_env})"
                draft_default_ep = {"value": project.default_endpoint_id or "__global__"}

                async def _save_proj_default_ep(new_val: str) -> None:
                    draft_default_ep["value"] = new_val
                    target_eid = None if new_val == "__global__" else new_val
                    cur_proj = await service.get_project(project_id)
                    await service.update_project_config(
                        cur_proj.model_copy(update={"default_endpoint_id": target_eid})
                    )
                    db_dirty["value"] = True
                    ui.notify("已更新项目默认 SDK 端点", type="positive")

                with ui.card().props("flat bordered").classes("w-full q-pa-sm"):
                    ui.label("项目默认 SDK 端点").classes("text-caption font-medium q-mb-xs")
                    ep_sel = (
                        ui.select(
                            options=ep_opts,
                            value=(
                                draft_default_ep["value"]
                                if draft_default_ep["value"] in ep_opts
                                else "__global__"
                            ),
                            label="选择全局已配置的端点",
                        )
                        .props("dense outlined")
                        .classes("w-full")
                    )
                    ep_sel.on(
                        "update:model-value",
                        lambda e: ui.timer(
                            0.01,
                            lambda v=str(e.args or "__global__"): _save_proj_default_ep(v),
                            once=True,
                        ),
                    )

            # Panel 2: 自定义阶段与子代理绑定
            with ui.tab_panel(tab_stages).classes("q-pa-sm"):
                with ui.row().classes("w-full items-center justify-between gap-2 wrap q-mb-sm"):
                    with ui.row().classes("items-center gap-2 wrap"):

                        def _apply_template(tpl: str) -> None:
                            draft_stages.clear()
                            draft_stages.extend(get_stage_template(tpl))
                            render_stages_editor.refresh()
                            ui.notify(f"已套用模板: {tpl}（记得点击底部保存）", type="info")

                        ui.button(
                            "默认 4 阶段模板",
                            icon="view_week",
                            on_click=lambda: _apply_template("default_4"),
                        ).props("outline color=primary size=sm")

                    def _add_custom_stage() -> None:
                        new_id = f"stage_{uuid.uuid4().hex[:6]}"
                        tools, allowed, disallowed, perm = STAGE_MODE_DEFAULT_TOOLS[
                            StageMode.INTERACTIVE_READONLY
                        ]
                        draft_stages.append(
                            StageDefinition(
                                id=new_id,
                                name=f"自定义阶段 {len(draft_stages) + 1}",
                                mode=StageMode.INTERACTIVE_READONLY,
                                agent_source="preset",
                                agent_id="architect",
                                allow_skip=True,
                                tools=list(tools),
                                allowed_tools=list(allowed),
                                disallowed_tools=list(disallowed),
                                permission_mode=perm,
                            )
                        )
                        render_stages_editor.refresh()

                    ui.button("新增阶段", icon="add", on_click=_add_custom_stage).props(
                        "unelevated color=secondary size=sm"
                    )

                with ui.card().props("flat bordered").classes("w-full q-pa-sm q-mb-sm bg-grey-1"):
                    ui.label("项目默认验收命令（确定性硬闸门）").classes(
                        "text-caption font-medium q-mb-xs"
                    )
                    acc_in = (
                        ui.textarea(
                            label="每行一条命令，如 npm run build 或 .venv/bin/pytest -q",
                            value=draft_acceptance_text["value"],
                            placeholder="npm run build\n.venv/bin/pytest -q",
                        )
                        .props("dense outlined autogrow rows=2")
                        .classes("w-full font-mono bg-white")
                    )
                    acc_in.on_value_change(
                        lambda e: draft_acceptance_text.__setitem__("value", str(e.value or ""))
                    )

                stages_container = ui.column().classes("w-full")
                with stages_container:
                    render_stages_editor()

            # Panel 3: Git 规范
            with ui.tab_panel(tab_git).classes("q-pa-sm"):
                if not project.is_git_repo:
                    with ui.card().props("flat bordered").classes("w-full q-pa-md bg-grey-1"):
                        ui.label(
                            "当前项目为非 Git 目录，分支命名与 Commit 规范仅对 Git 仓库生效。"
                        ).classes("text-body2 text-grey-7")
                else:
                    with ui.card().props("flat bordered").classes("w-full q-pa-md gap-3"):
                        ui.label("分支命名与 Commit 提交规范").classes(
                            "text-subtitle2 font-semibold"
                        )
                        preview_branch_lbl = ui.label("").classes(
                            "text-caption font-mono text-teal-8 bg-teal-1 q-px-sm q-py-xs rounded"
                        )
                        preview_commit_lbl = ui.label("").classes(
                            "text-caption font-mono text-indigo-8 bg-indigo-1 "
                            "q-px-sm q-py-xs rounded"
                        )

                        def _refresh_git_previews() -> None:
                            preview_branch_lbl.text = "分支示例: " + render_branch_name(
                                draft_git.branch_template,
                                change_type="feat",
                                slug="example-task",
                            )
                            preview_commit_lbl.text = "Commit 示例: " + render_commit_message(
                                draft_git.commit_template,
                                change_type="feat",
                                scope="coupon",
                                subject="新增优惠券审批模块",
                            )

                        br_tpl_in = (
                            ui.input(
                                label=(
                                    "分支命名模板（支持 {type} {month} {yyyymm} {date} "
                                    "{slug} {ticket} {task_id}）"
                                ),
                                value=draft_git.branch_template,
                            )
                            .props("dense outlined")
                            .classes("w-full")
                        )
                        br_tpl_in.on_value_change(
                            lambda e: (
                                setattr(draft_git, "branch_template", str(e.value or "")),
                                _refresh_git_previews(),
                            )
                        )

                        cm_tpl_in = (
                            ui.input(
                                label="Commit 模板（支持 {type} {scope} {subject} {ticket}）",
                                value=draft_git.commit_template,
                            )
                            .props("dense outlined")
                            .classes("w-full")
                        )
                        cm_tpl_in.on_value_change(
                            lambda e: (
                                setattr(draft_git, "commit_template", str(e.value or "")),
                                _refresh_git_previews(),
                            )
                        )

                        with ui.row().classes("w-full gap-3 wrap"):
                            types_in = (
                                ui.input(
                                    label="允许的 type 列表（逗号分隔）",
                                    value=draft_allowed_types_text["value"],
                                )
                                .props("dense outlined")
                                .classes("flex-1 min-w-[220px]")
                            )
                            types_in.on_value_change(
                                lambda e: draft_allowed_types_text.__setitem__(
                                    "value", str(e.value or "")
                                )
                            )

                            ui.select(
                                options={"zh": "中文（zh）", "en": "英文（en）"},
                                value=draft_git.commit_language,
                                label="Commit 语言",
                                on_change=lambda e: setattr(
                                    draft_git, "commit_language", str(e.value or "zh")
                                ),
                            ).props("dense outlined").classes("w-40")

                        _refresh_git_previews()

            # Panel 4: 数据库环境（只读凭证代理）
            with ui.tab_panel(tab_db).classes("q-pa-sm"):
                with ui.column().classes("w-full gap-3"):
                    ui.label(
                        "仅保存非敏感连接信息与 secret_ref；密码/DSN 加密存放于系统钥匙串或本地 "
                        "vault.enc（绝不写入账本、Git 或 AI Prompt）。"
                    ).classes("text-caption text-grey-7")

                    db_dirty = {"value": False}
                    db_list_box = ui.column().classes("w-full gap-2")

                    @ui.refreshable
                    def render_db_profiles_list() -> None:
                        if not draft_db_profiles:
                            ui.label("尚未配置只读数据库环境。").classes(
                                "text-grey-6 q-pa-sm border rounded w-full text-center text-caption"
                            )
                            return
                        for prof in list(draft_db_profiles):
                            with ui.card().props("flat bordered").classes("w-full q-pa-sm"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 flex-wrap"
                                ):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.label(prof.label).classes("font-medium text-body2")
                                        ui.badge(prof.dialect.value, color="blue-grey-6")
                                        env_color = (
                                            "negative"
                                            if prof.env_tier == DbEnvTier.PROD_BLOCKED
                                            else "teal-7"
                                        )
                                        ui.badge(prof.env_tier.value, color=env_color)
                                        ui.badge(
                                            f"max: {prof.max_mode.value}",
                                            color="indigo-7",
                                        ).props("outline")
                                        if not prof.confirmed_readonly:
                                            ui.badge("未确认只读", color="amber-8")

                                    with ui.row().classes("items-center gap-1"):

                                        async def _test_prof(pid: str = prof.profile_id) -> None:
                                            try:
                                                res = await service.test_db_profile(project_id, pid)
                                                if res.ok:
                                                    ui.notify(
                                                        f"连通正常 · 可见表 {res.visible_tables} "
                                                        f"张 · {res.latency_ms}ms",
                                                        type="positive",
                                                    )
                                                else:
                                                    ui.notify(
                                                        f"[{res.code.value}] {res.message}",
                                                        type="warning",
                                                    )
                                            except Exception as exc:
                                                ui.notify(f"探测失败: {exc}", type="negative")

                                        async def _del_prof(pid: str = prof.profile_id) -> None:
                                            try:
                                                saved_proj = await service.delete_db_profile(
                                                    project_id, pid
                                                )
                                                draft_db_profiles[:] = [
                                                    p.model_copy(deep=True)
                                                    for p in saved_proj.db_profiles
                                                ]
                                                db_dirty["value"] = True
                                                render_db_profiles_list.refresh()
                                                ui.notify("已移除数据库环境", type="info")
                                            except Exception as exc:
                                                ui.notify(f"删除失败: {exc}", type="negative")

                                        ui.button(
                                            "测试连通",
                                            icon="cable",
                                            on_click=_test_prof,
                                        ).props("flat dense size=sm color=primary")
                                        ui.button(
                                            icon="delete_outline",
                                            on_click=_del_prof,
                                        ).props("flat dense round size=sm color=negative")

                                desc_loc = (
                                    f"database={prof.database}"
                                    if prof.dialect == DbDialect.SQLITE
                                    else f"{prof.host or '-'}:{prof.port or '-'}/{prof.database}"
                                )
                                ui.label(
                                    f"ID: {prof.profile_id} · {desc_loc} · ref={prof.secret_ref}"
                                ).classes("text-caption text-grey-7 font-mono")

                    with db_list_box:
                        render_db_profiles_list()

                    with (
                        ui.expansion(
                            "新增 / 更新只读数据库环境",
                            icon="add_circle_outline",
                            value=not draft_db_profiles,
                        )
                        .classes("w-full border rounded bg-grey-1")
                        .props("dense")
                    ) as db_form_expansion:
                        with ui.column().classes("w-full q-pa-sm gap-2"):
                            with ui.row().classes("w-full gap-2 wrap"):
                                db_label_in = (
                                    ui.input(label="环境名称", placeholder="例如：开发只读库")
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[160px]")
                                )
                                db_id_in = ui.input(label="环境 ID（自动）")
                                db_id_in.set_visibility(False)
                                db_dialect_in = (
                                    ui.select(
                                        options={
                                            DbDialect.SQLITE.value: "SQLite",
                                            DbDialect.MYSQL.value: "MySQL",
                                            DbDialect.POSTGRES.value: "PostgreSQL",
                                        },
                                        value=DbDialect.MYSQL.value,
                                        label="方言",
                                    )
                                    .props("dense outlined")
                                    .classes("w-32")
                                )
                                db_tier_in = (
                                    ui.select(
                                        options={
                                            DbEnvTier.LOCAL.value: "local",
                                            DbEnvTier.DEV.value: "dev",
                                            DbEnvTier.TEST.value: "test",
                                            DbEnvTier.PROD_BLOCKED.value: "prod_blocked",
                                        },
                                        value=DbEnvTier.DEV.value,
                                        label="环境等级",
                                    )
                                    .props("dense outlined")
                                    .classes("w-32")
                                )

                            with ui.row().classes("w-full gap-2 wrap"):
                                db_host_in = (
                                    ui.input(label="Host", placeholder="127.0.0.1")
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[140px]")
                                )
                                db_port_in = (
                                    ui.input(label="Port", placeholder="3306")
                                    .props("dense outlined")
                                    .classes("w-20")
                                )
                                db_name_in = (
                                    ui.input(label="数据库名 (Database)")
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[200px]")
                                )

                                def _sync_db_dialect_labels() -> None:
                                    is_sq = str(db_dialect_in.value) == DbDialect.SQLITE.value
                                    lbl = "SQLite 文件路径" if is_sq else "数据库名 (Database)"
                                    db_name_in.props(f'label="{lbl}"')
                                    db_name_in.update()

                                _sync_db_dialect_labels()
                                db_dialect_in.on(
                                    "update:model-value",
                                    lambda _e: _sync_db_dialect_labels(),
                                )

                            with ui.row().classes("w-full gap-2 wrap"):
                                db_user_in = (
                                    ui.input(label="用户名（写入本地凭证库）")
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[140px]")
                                )
                                db_pwd_in = (
                                    ui.input(
                                        label="密码（遮罩输入，写入本地凭证库）",
                                        password=True,
                                        password_toggle_button=True,
                                    )
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[160px]")
                                )
                                db_max_mode_in = (
                                    ui.select(
                                        options={
                                            DbAccessMode.SCHEMA_ONLY.value: "仅结构 (schema_only)",
                                            DbAccessMode.READONLY_ROWS.value: (
                                                "只读抽样 (readonly_rows)"
                                            ),
                                        },
                                        value=DbAccessMode.READONLY_ROWS.value,
                                        label="允许最高粒度",
                                    )
                                    .props("dense outlined")
                                    .classes("w-48")
                                )

                            db_schemas_in = (
                                ui.input(
                                    label="允许的 Schema（可选，逗号分隔）",
                                    placeholder="public, app_dev",
                                )
                                .props("dense outlined")
                                .classes("w-full")
                            )

                            with ui.row().classes(
                                "w-full items-center justify-between gap-2 flex-wrap"
                            ):
                                db_ro_chk = ui.checkbox(
                                    "我确认该账号为最小权限只读账号（严禁连接生产环境）",
                                    value=False,
                                )

                                async def _save_new_db_profile() -> None:
                                    label = str(db_label_in.value or "").strip()
                                    if not label:
                                        ui.notify("请填写环境名称", type="warning")
                                        return
                                    pid = (
                                        str(db_id_in.value or "").strip()
                                        or f"db-{uuid.uuid4().hex[:6]}"
                                    )
                                    port_raw = str(db_port_in.value or "").strip()
                                    port_val = int(port_raw) if port_raw.isdigit() else None
                                    schemas = [
                                        s.strip()
                                        for s in str(db_schemas_in.value or "").split(",")
                                        if s.strip()
                                    ]
                                    prof = DbProfile(
                                        profile_id=pid,
                                        label=label,
                                        dialect=DbDialect(str(db_dialect_in.value or "mysql")),
                                        env_tier=DbEnvTier(str(db_tier_in.value or "dev")),
                                        host=str(db_host_in.value or "").strip() or None,
                                        port=port_val,
                                        database=str(db_name_in.value or "").strip(),
                                        secret_ref=f"vault:{project_id}:{pid}",
                                        allowed_schemas=schemas,
                                        default_mode=DbAccessMode.SCHEMA_ONLY,
                                        max_mode=DbAccessMode(
                                            str(db_max_mode_in.value or "readonly_rows")
                                        ),
                                        confirmed_readonly=bool(db_ro_chk.value),
                                    )
                                    user_val = str(db_user_in.value or "").strip()
                                    pwd_val = str(db_pwd_in.value or "")
                                    secret_payload: str | None = None
                                    if user_val or pwd_val:
                                        import json as _json

                                        secret_payload = _json.dumps(
                                            {"username": user_val, "password": pwd_val}
                                        )
                                    try:
                                        saved_proj = await service.save_db_profile(
                                            project_id,
                                            prof,
                                            secret_payload=secret_payload,
                                        )
                                        draft_db_profiles[:] = [
                                            p.model_copy(deep=True) for p in saved_proj.db_profiles
                                        ]
                                        db_pwd_in.value = ""
                                        db_dirty["value"] = True
                                        db_form_expansion.value = False
                                        render_db_profiles_list.refresh()
                                        ui.notify(
                                            f"已保存数据库环境「{label}」，可直接点击「测试连通」",
                                            type="positive",
                                        )
                                    except Exception as exc:
                                        ui.notify(f"保存数据库环境失败: {exc}", type="negative")

                                ui.button(
                                    "保存数据库环境",
                                    icon="save",
                                    on_click=_save_new_db_profile,
                                ).props("unelevated color=primary size=sm")

            # Panel 5: E2E 与认证
            with ui.tab_panel(tab_e2e).classes("q-pa-sm"):
                with ui.column().classes("w-full gap-3"):
                    ui.label(
                        "配置可供会话顶栏 `E2E:` 徽标与独立 E2E 会话选用的运行目标与认证 Profile；"
                        "默认 loopback_only 严禁对局域网可见，凭证仅写入本地 SecretVault。"
                    ).classes("text-caption text-grey-7")

                    # ---- 1. 运行目标 (RuntimeTarget) ----
                    ui.label("1. 运行目标 (RuntimeTarget)").classes("text-subtitle2 font-semibold")
                    target_list_box = ui.column().classes("w-full gap-2")

                    @ui.refreshable
                    def render_runtime_targets_list() -> None:
                        if not draft_runtime_targets:
                            ui.label("尚未配置 E2E 运行目标。").classes(
                                "text-grey-6 q-pa-sm border rounded w-full text-center text-caption"
                            )
                            return
                        for tgt in list(draft_runtime_targets):
                            with ui.card().props("flat bordered").classes("w-full q-pa-sm"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 flex-wrap"
                                ):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.label(tgt.name).classes("font-medium text-body2")
                                        ui.badge(tgt.mode.value, color="purple-7")
                                        np_color = (
                                            "deep-orange-7"
                                            if tgt.network_policy
                                            == NetworkExposurePolicy.LAN_ALLOWED
                                            else "teal-7"
                                        )
                                        ui.badge(tgt.network_policy.value, color=np_color).props(
                                            "outline"
                                        )

                                    def _del_target(tid: str = tgt.id) -> None:
                                        draft_runtime_targets[:] = [
                                            x for x in draft_runtime_targets if x.id != tid
                                        ]
                                        render_runtime_targets_list.refresh()
                                        ui.notify(
                                            "已从草稿移除（点击保存项目配置生效）", type="info"
                                        )

                                    ui.button(
                                        icon="delete_outline",
                                        on_click=_del_target,
                                    ).props("flat dense round size=sm color=negative")

                                if tgt.mode == RuntimeMode.REMOTE_URL:
                                    ui.label(f"ID: {tgt.id} · url={tgt.base_url or '-'}").classes(
                                        "text-caption text-grey-7 font-mono"
                                    )
                                else:
                                    svc_desc = " ; ".join(
                                        f"{s.id}: {s.static_dist_dir or s.command or '-'}"
                                        for s in tgt.services
                                    )
                                    ui.label(f"ID: {tgt.id} · {svc_desc or '无服务定义'}").classes(
                                        "text-caption text-grey-7 font-mono"
                                    )

                    with target_list_box:
                        render_runtime_targets_list()

                    with (
                        ui.expansion(
                            "新增运行目标 (RuntimeTarget)",
                            icon="add_circle_outline",
                            value=not draft_runtime_targets,
                        )
                        .classes("w-full border rounded bg-grey-1")
                        .props("dense")
                    ) as target_form_exp:
                        with ui.column().classes("w-full q-pa-sm gap-2"):
                            with ui.row().classes("w-full gap-2 wrap"):
                                e2e_name_in = (
                                    ui.input(label="目标名称", placeholder="例如：本地全栈")
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[160px]")
                                )
                                e2e_id_in = (
                                    ui.input(label="目标 ID", placeholder="local-fullstack")
                                    .props("dense outlined")
                                    .classes("w-40")
                                )
                                e2e_mode_in = (
                                    ui.select(
                                        options={
                                            RuntimeMode.NATIVE_PROCESS.value: (
                                                "本机轻量原生 (native_process)"
                                            ),
                                            RuntimeMode.REMOTE_URL.value: (
                                                "直连测试环境 (remote_url)"
                                            ),
                                        },
                                        value=RuntimeMode.NATIVE_PROCESS.value,
                                        label="运行模式",
                                    )
                                    .props("dense outlined")
                                    .classes("w-56")
                                )
                                e2e_np_in = (
                                    ui.select(
                                        options={
                                            NetworkExposurePolicy.LOOPBACK_ONLY.value: (
                                                "仅本机回环 (loopback_only)"
                                            ),
                                            NetworkExposurePolicy.LAN_ALLOWED.value: (
                                                "允许局域网 (lan_allowed)"
                                            ),
                                        },
                                        value=NetworkExposurePolicy.LOOPBACK_ONLY.value,
                                        label="网络可见性",
                                    )
                                    .props("dense outlined")
                                    .classes("w-52")
                                )

                            e2e_remote_url_in = (
                                ui.input(
                                    label="远端地址（仅 remote_url 模式必填）",
                                    placeholder="https://staging.example.com",
                                )
                                .props("dense outlined")
                                .classes("w-full")
                            )
                            with ui.row().classes("w-full gap-2 wrap"):
                                e2e_be_cwd_in = (
                                    ui.input(label="后端目录", value="backend")
                                    .props("dense outlined")
                                    .classes("w-32")
                                )
                                e2e_be_cmd_in = (
                                    ui.input(
                                        label="后端启动命令（支持 {PORT} / {HOST}）",
                                        placeholder=(
                                            "java -Xmx256m -jar app.jar --server.port={PORT}"
                                        ),
                                    )
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[240px]")
                                )
                                e2e_be_hc_in = (
                                    ui.input(
                                        label="后端健康检查路径",
                                        value="/actuator/health",
                                    )
                                    .props("dense outlined")
                                    .classes("w-44")
                                )
                            with ui.row().classes("w-full gap-2 wrap"):
                                e2e_fe_cwd_in = (
                                    ui.input(label="前端目录", value="frontend")
                                    .props("dense outlined")
                                    .classes("w-32")
                                )
                                e2e_fe_dist_in = (
                                    ui.input(label="前端静态产物目录", value="dist")
                                    .props("dense outlined")
                                    .classes("w-36")
                                )
                                e2e_fe_proxy_in = (
                                    ui.input(
                                        label="API 反代映射（前缀=目标，可选）",
                                        placeholder="/api/=${services.backend.url}/api/",
                                    )
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[240px]")
                                )

                            async def _save_runtime_target() -> None:
                                name = str(e2e_name_in.value or "").strip()
                                if not name:
                                    ui.notify("请填写运行目标名称", type="warning")
                                    return
                                tid = (
                                    str(e2e_id_in.value or "").strip()
                                    or f"tgt-{uuid.uuid4().hex[:6]}"
                                )
                                mode = RuntimeMode(str(e2e_mode_in.value or "native_process"))
                                npol = NetworkExposurePolicy(
                                    str(e2e_np_in.value or "loopback_only")
                                )
                                services: list[ServiceSpec] = []
                                remote_url: str | None = None
                                if mode == RuntimeMode.REMOTE_URL:
                                    remote_url = str(e2e_remote_url_in.value or "").strip()
                                    if not remote_url:
                                        ui.notify("remote_url 模式必须填写远端地址", type="warning")
                                        return
                                else:
                                    be_cmd = str(e2e_be_cmd_in.value or "").strip()
                                    if be_cmd:
                                        services.append(
                                            ServiceSpec(
                                                id="backend",
                                                cwd_rel=str(
                                                    e2e_be_cwd_in.value or "backend"
                                                ).strip()
                                                or "backend",
                                                command=be_cmd,
                                                port_env_var=None,
                                                healthcheck=HealthCheckSpec(
                                                    target=str(e2e_be_hc_in.value or "/").strip()
                                                    or "/",
                                                    timeout_s=90.0,
                                                ),
                                            )
                                        )
                                    fe_dist = str(e2e_fe_dist_in.value or "").strip()
                                    if fe_dist:
                                        proxy_map: dict[str, str] = {}
                                        raw_proxy = str(e2e_fe_proxy_in.value or "").strip()
                                        if raw_proxy and "=" in raw_proxy:
                                            k, v = raw_proxy.split("=", 1)
                                            if k.strip() and v.strip():
                                                proxy_map[k.strip()] = v.strip()
                                        services.append(
                                            ServiceSpec(
                                                id="frontend",
                                                cwd_rel=str(
                                                    e2e_fe_cwd_in.value or "frontend"
                                                ).strip()
                                                or "frontend",
                                                static_dist_dir=fe_dist,
                                                proxy_routes=proxy_map,
                                                depends_on=["backend"] if be_cmd else [],
                                                healthcheck=HealthCheckSpec(
                                                    target="/", timeout_s=15.0
                                                ),
                                            )
                                        )
                                    if not services:
                                        ui.notify(
                                            "native_process 模式至少填写后端命令或前端产物目录",
                                            type="warning",
                                        )
                                        return

                                tgt = RuntimeTarget(
                                    id=tid,
                                    name=name,
                                    mode=mode,
                                    network_policy=npol,
                                    base_url=remote_url,
                                    services=services,
                                )
                                draft_runtime_targets[:] = [
                                    x for x in draft_runtime_targets if x.id != tid
                                ]
                                draft_runtime_targets.append(tgt)
                                try:
                                    await service.update_project_config(_build_draft_config())
                                    db_dirty["value"] = True
                                    target_form_exp.value = False
                                    render_runtime_targets_list.refresh()
                                    ui.notify(f"已保存运行目标「{name}」", type="positive")
                                except Exception as exc:
                                    ui.notify(f"保存运行目标失败: {exc}", type="negative")

                            with ui.row().classes("w-full justify-end"):
                                ui.button(
                                    "保存运行目标",
                                    icon="save",
                                    on_click=_save_runtime_target,
                                ).props("unelevated color=primary size=sm")

                    ui.separator()

                    # ---- 2. 认证 Profile (AuthProfile) ----
                    ui.label("2. 认证 Profile (AuthProfile · 凭证仅进 SecretVault)").classes(
                        "text-subtitle2 font-semibold"
                    )
                    auth_list_box = ui.column().classes("w-full gap-2")

                    @ui.refreshable
                    def render_auth_profiles_list() -> None:
                        if not draft_auth_profiles:
                            ui.label("尚未配置认证 Profile。").classes(
                                "text-grey-6 q-pa-sm border rounded w-full text-center text-caption"
                            )
                            return
                        for ap in list(draft_auth_profiles):
                            with ui.card().props("flat bordered").classes("w-full q-pa-sm"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 flex-wrap"
                                ):
                                    with ui.row().classes("items-center gap-2"):
                                        ui.label(ap.label).classes("font-medium text-body2")
                                        ui.badge(ap.mode, color="indigo-7").props("outline")

                                    async def _del_auth(pid: str = ap.profile_id) -> None:
                                        try:
                                            saved_p = await service.delete_auth_profile(
                                                project_id, pid
                                            )
                                            draft_auth_profiles[:] = [
                                                a.model_copy(deep=True)
                                                for a in saved_p.auth_profiles
                                            ]
                                            db_dirty["value"] = True
                                            render_auth_profiles_list.refresh()
                                            ui.notify("已移除认证 Profile", type="info")
                                        except Exception as exc:
                                            ui.notify(f"删除失败: {exc}", type="negative")

                                    ui.button(
                                        icon="delete_outline",
                                        on_click=_del_auth,
                                    ).props("flat dense round size=sm color=negative")
                                ui.label(
                                    f"ID: {ap.profile_id} · 探活: {ap.validate_url or '-'} · "
                                    f"ref={ap.secret_ref}"
                                ).classes("text-caption text-grey-7 font-mono")

                    with auth_list_box:
                        render_auth_profiles_list()

                    with (
                        ui.expansion(
                            "新增认证 Profile",
                            icon="lock_outline",
                            value=False,
                        )
                        .classes("w-full border rounded bg-grey-1")
                        .props("dense")
                    ) as auth_form_exp:
                        with ui.column().classes("w-full q-pa-sm gap-2"):
                            with ui.row().classes("w-full gap-2 wrap"):
                                ap_label_in = (
                                    ui.input(label="名称", placeholder="例如：Staging SSO 登录态")
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[160px]")
                                )
                                ap_id_in = (
                                    ui.input(label="ID", placeholder="staging-sso")
                                    .props("dense outlined")
                                    .classes("w-36")
                                )
                                ap_mode_in = (
                                    ui.select(
                                        options={
                                            "storage_state": "storage_state（浏览器登录态）",
                                            "api_secret": "api_secret（Token/密钥）",
                                            "seeded_test_account": (
                                                "seeded_test_account（测试账号）"
                                            ),
                                        },
                                        value="storage_state",
                                        label="模式",
                                    )
                                    .props("dense outlined")
                                    .classes("w-56")
                                )
                            with ui.row().classes("w-full gap-2 wrap"):
                                ap_origins_in = (
                                    ui.input(
                                        label="允许的 Origin（逗号分隔）",
                                        placeholder="http://127.0.0.1:5373",
                                    )
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[200px]")
                                )
                                ap_val_url_in = (
                                    ui.input(
                                        label="探活 URL（可选）",
                                        placeholder="http://127.0.0.1:5373/api/auth/me",
                                    )
                                    .props("dense outlined")
                                    .classes("flex-1 min-w-[200px]")
                                )
                            ap_secret_in = (
                                ui.input(
                                    label="登录态 JSON / Token（遮罩输入，仅存本地 SecretVault）",
                                    password=True,
                                    password_toggle_button=True,
                                )
                                .props("dense outlined")
                                .classes("w-full")
                            )

                            async def _save_auth_prof() -> None:
                                label = str(ap_label_in.value or "").strip()
                                if not label:
                                    ui.notify("请填写认证 Profile 名称", type="warning")
                                    return
                                pid = (
                                    str(ap_id_in.value or "").strip()
                                    or f"auth-{uuid.uuid4().hex[:6]}"
                                )
                                origins = [
                                    o.strip()
                                    for o in str(ap_origins_in.value or "").split(",")
                                    if o.strip()
                                ]
                                ap = AuthProfile(
                                    profile_id=pid,
                                    label=label,
                                    mode=str(ap_mode_in.value or "storage_state"),  # type: ignore[arg-type]
                                    allowed_origins=origins,
                                    validate_url=str(ap_val_url_in.value or "").strip() or None,
                                    secret_ref=f"vault:{project_id}:auth:{pid}",
                                )
                                secret_val = str(ap_secret_in.value or "").strip() or None
                                try:
                                    saved_p = await service.save_auth_profile(
                                        project_id,
                                        ap,
                                        secret_payload=secret_val,
                                    )
                                    draft_auth_profiles[:] = [
                                        a.model_copy(deep=True) for a in saved_p.auth_profiles
                                    ]
                                    ap_secret_in.value = ""
                                    db_dirty["value"] = True
                                    auth_form_exp.value = False
                                    render_auth_profiles_list.refresh()
                                    ui.notify(f"已保存认证 Profile「{label}」", type="positive")
                                except Exception as exc:
                                    ui.notify(f"保存认证 Profile 失败: {exc}", type="negative")

                            with ui.row().classes("w-full justify-end"):
                                ui.button(
                                    "保存认证 Profile",
                                    icon="save",
                                    on_click=_save_auth_prof,
                                ).props("unelevated color=primary size=sm")

            # Panel 6: 参考仓库（严格只读，可选独立只读 LSP）
            with ui.tab_panel(tab_refs).classes("q-pa-sm"):
                with ui.column().classes("w-full gap-3"):
                    ui.label(
                        "挂载只读参考仓库用于跨仓对照与只读语义查询；严格禁止任何写入操作。"
                        "可在会话顶栏按需切换当前会话挂载的参考仓。"
                    ).classes("text-caption text-grey-7")

                    refs_list_box = ui.column().classes("w-full gap-2")

                    @ui.refreshable
                    def render_ref_repos_list() -> None:
                        if not draft_ref_repos:
                            ui.label("尚未配置只读参考仓库。").classes(
                                "text-grey-6 q-pa-sm border rounded w-full text-center text-caption"
                            )
                            return
                        for ref in list(draft_ref_repos):
                            exists = Path(ref.root_path).expanduser().exists()
                            with ui.card().props("flat bordered").classes("w-full q-pa-sm"):
                                with ui.row().classes(
                                    "w-full items-center justify-between gap-2 flex-wrap"
                                ):
                                    with ui.row().classes("items-center gap-2 flex-wrap"):
                                        ui.badge(ref.alias, color="cyan-8")
                                        ui.badge(
                                            "存在" if exists else "缺失",
                                            color="teal-7" if exists else "negative",
                                        )
                                        ui.badge(
                                            "只读 LSP" if ref.enable_lsp else "仅读文件",
                                            color="indigo-7" if ref.enable_lsp else "blue-grey-6",
                                        ).props("outline")
                                        if ref.purpose:
                                            ui.label(ref.purpose).classes("text-body2 text-grey-8")

                                    async def _del_ref(rid: str = ref.id) -> None:
                                        try:
                                            saved_p = await service.delete_reference_repo(
                                                project_id, rid
                                            )
                                            draft_ref_repos[:] = [
                                                r.model_copy(deep=True)
                                                for r in saved_p.reference_repos
                                            ]
                                            db_dirty["value"] = True
                                            render_ref_repos_list.refresh()
                                            ui.notify("已移除参考仓库", type="info")
                                        except Exception as exc:
                                            ui.notify(f"移除参考仓库失败: {exc}", type="negative")

                                    with ui.row().classes("items-center gap-1"):
                                        ui.button(
                                            icon="edit",
                                            on_click=lambda r=ref: _open_ref_repo_dialog(r),
                                        ).props("flat dense round size=sm color=primary").tooltip(
                                            "编辑"
                                        )
                                        ui.button(
                                            icon="delete_outline",
                                            on_click=_del_ref,
                                        ).props("flat dense round size=sm color=negative").tooltip(
                                            "移除"
                                        )

                                ui.label(ref.root_path).classes(
                                    "text-caption text-grey-7 font-mono break-all"
                                )

                    existing_projects = await service.ledger.list_projects()
                    quick_opts = {
                        p.root_path: f"{p.name} ({p.root_path})"
                        for p in existing_projects
                        if p.project_id != project_id
                    }

                    def _open_ref_repo_dialog(target_ref: ReferenceRepo | None = None) -> None:
                        is_edit = target_ref is not None
                        picked_ref = {
                            "root_path": target_ref.root_path if target_ref else "",
                            "alias": target_ref.alias if target_ref else "",
                        }
                        with (
                            ui.dialog() as r_dlg,
                            ui.card().classes("w-[540px] max-w-[94vw] gap-2"),
                        ):
                            ui.label("编辑只读参考仓库" if is_edit else "新增只读参考仓库").classes(
                                "text-subtitle1 font-semibold"
                            )
                            info_box = ui.column().classes("w-full gap-1")
                            info_box.set_visibility(bool(picked_ref["root_path"]))
                            with info_box:
                                ref_alias_lbl = ui.label(
                                    f"别名：{picked_ref['alias']}" if picked_ref["alias"] else ""
                                ).classes("text-caption font-semibold text-cyan-9")
                                ref_path_lbl = ui.label(picked_ref["root_path"]).classes(
                                    "text-caption font-mono text-grey-8 "
                                    "bg-grey-2 q-pa-xs rounded break-all w-full"
                                )

                            def _apply_ref_dir(chosen: str) -> None:
                                cleaned = chosen.strip()
                                if not cleaned:
                                    picked_ref["root_path"] = ""
                                    picked_ref["alias"] = ""
                                    info_box.set_visibility(False)
                                    save_ref_btn.disable()
                                    return
                                alias = Path(cleaned).name or "ref-repo"
                                picked_ref["root_path"] = cleaned
                                picked_ref["alias"] = alias
                                ref_alias_lbl.text = f"别名：{alias}"
                                ref_path_lbl.text = cleaned
                                info_box.set_visibility(True)
                                save_ref_btn.enable()

                            with ui.row().classes("w-full items-center gap-2"):
                                ui.button(
                                    "浏览目录",
                                    icon="folder_open",
                                    on_click=lambda: open_local_path_picker(
                                        title="选择本地参考仓库目录",
                                        start_dir=picked_ref["root_path"] or None,
                                        allow_files=False,
                                        on_select=lambda p: _apply_ref_dir(str(p)),
                                    ),
                                ).props("outline dense color=primary")
                            if quick_opts:
                                q_sel = (
                                    ui.select(
                                        options=quick_opts,
                                        label="或快速选择已登记的其他项目",
                                    )
                                    .props("dense outlined clearable")
                                    .classes("w-full")
                                )
                                q_sel.on(
                                    "update:model-value",
                                    lambda e: _apply_ref_dir(str(e.args or "")),
                                )
                            ref_purpose_in = (
                                ui.input(
                                    label="用途说明（可选）",
                                    value=target_ref.purpose if target_ref else "",
                                    placeholder="例如：旧版订单接口对照",
                                )
                                .props("dense outlined")
                                .classes("w-full")
                            )
                            ref_lsp_chk = ui.checkbox(
                                "启用独立只读 LSP",
                                value=bool(target_ref.enable_lsp) if target_ref else False,
                            )

                            async def _save_ref_repo() -> None:
                                root_path = picked_ref["root_path"].strip()
                                alias = picked_ref["alias"].strip()
                                if not alias or not root_path:
                                    ui.notify("请先通过「浏览目录」选择参考仓库", type="warning")
                                    return
                                repo = ReferenceRepo(
                                    id=(
                                        target_ref.id
                                        if target_ref
                                        else f"ref-{uuid.uuid4().hex[:6]}"
                                    ),
                                    alias=alias,
                                    root_path=root_path,
                                    purpose=str(ref_purpose_in.value or "").strip(),
                                    enable_lsp=bool(ref_lsp_chk.value),
                                )
                                try:
                                    saved_p = await service.save_reference_repo(project_id, repo)
                                    draft_ref_repos[:] = [
                                        r.model_copy(deep=True) for r in saved_p.reference_repos
                                    ]
                                    db_dirty["value"] = True
                                    r_dlg.close()
                                    render_ref_repos_list.refresh()
                                    action_lbl = "更新" if is_edit else "添加"
                                    ui.notify(
                                        f"已{action_lbl}参考仓库「{alias}」",
                                        type="positive",
                                    )
                                except Exception as exc:
                                    action_lbl = "更新" if is_edit else "添加"
                                    ui.notify(
                                        f"{action_lbl}参考仓库失败: {exc}",
                                        type="negative",
                                    )

                            with ui.row().classes("w-full justify-end gap-2"):
                                ui.button("取消", on_click=r_dlg.close).props("flat size=sm")
                                save_ref_btn = ui.button(
                                    "保存" if is_edit else "添加参考仓库",
                                    icon="save" if is_edit else "add",
                                    on_click=_save_ref_repo,
                                ).props("unelevated color=primary size=sm")
                                if not picked_ref["root_path"]:
                                    save_ref_btn.disable()
                        r_dlg.open()

                    with ui.row().classes("w-full justify-end"):
                        ui.button(
                            "新增参考仓库",
                            icon="add",
                            on_click=lambda: _open_ref_repo_dialog(None),
                        ).props("outline dense color=primary size=sm")

                    with refs_list_box:
                        render_ref_repos_list()

        ui.separator().classes("shrink-0")

        # 底部操作栏（固定不随中部滚动）
        with ui.row().classes("w-full items-center justify-end gap-2 q-pt-xs shrink-0 flex-wrap"):
            with ui.row().classes("items-center gap-2"):
                ui.button("取消", on_click=dlg.close).props("flat")

                async def _on_save() -> None:
                    # 基础校验
                    for st in draft_stages:
                        if not st.name.strip():
                            ui.notify(f"阶段 {st.id} 名称不能为空", type="warning")
                            return
                        if not st.agent_id.strip():
                            ui.notify(f"阶段「{st.name}」尚未选择有效子代理", type="warning")
                            return
                    try:
                        updated = _build_draft_config()
                        await service.update_project_config(updated)
                        state.asset_reports[project_id] = await service.verify_project_assets(
                            project_id
                        )
                        await on_saved()
                        db_dirty["value"] = False
                        ui.notify(f"项目「{project.name}」配置已保存", type="positive")
                        dlg.close()
                    except Exception as exc:
                        ui.notify(f"保存配置失败: {exc}", type="negative")

                ui.button("保存项目配置", icon="save", on_click=_on_save).props(
                    "unelevated color=primary"
                )

    async def _sync_if_db_dirty() -> None:
        if db_dirty["value"]:
            db_dirty["value"] = False
            await on_saved()

    dlg.on("hide", _sync_if_db_dirty)
    dlg.open()
