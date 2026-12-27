"""左侧导航栏：多项目目录接入、资产核验摘要徽标、项目配置入口与多并行会话切换。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from nicegui import ui

from autodeme.assets.git_conventions import (
    DEFAULT_BRANCH_TEMPLATE,
    render_branch_name,
    render_commit_message,
)
from autodeme.db.spec import DbAccessMode, DbEnvTier
from autodeme.models import (
    AssetLink,
    BranchStrategy,
    GitConventionConfig,
    ProjectConfig,
    TaskRecord,
)
from autodeme.ui.components.dir_picker import open_directory_picker
from autodeme.ui.components.project_config_dialog import (
    open_delete_project_confirm_dialog,
    open_project_config_dialog,
)
from autodeme.ui.state import (
    TASK_STATUS_META,
    WorkbenchState,
    summarize_asset_reports,
)
from autodeme.workflow.machine import OrchestratorService


def _open_add_project_dialog(
    service: OrchestratorService,
    state: WorkbenchState,
    *,
    on_changed: Callable[[], Awaitable[None]],
) -> None:
    """弹出两步引导「导入项目」向导弹窗。"""
    wizard: dict[str, object] = {
        "step": 1,
        "root_path": "",
        "name": "",
        "is_git_repo": False,
        "current_branch": None,
        "local_branches": [],
        "discovered_assets": [],
        "selected_asset_ids": set(),
        "template": "default_4",
        "branch_template": DEFAULT_BRANCH_TEMPLATE,
        "commit_template": "{type}({scope}): {subject}",
        "allowed_types_text": "feat, fix, refactor, docs, test, chore",
        "commit_language": "zh",
        "env_net": "",
        "env_url": "",
    }

    with (
        ui.dialog() as dlg,
        ui.card()
        .style("width: min(720px, 95vw); max-width: 95vw; max-height: 88vh;")
        .classes("flex flex-col no-wrap overflow-hidden q-pa-md"),
    ):
        with ui.row().classes("w-full items-center justify-between shrink-0"):
            ui.label("导入项目向导").classes("text-h6 font-semibold")
            ui.button(icon="close", on_click=dlg.close).props("flat round dense")

        step_body = ui.column().classes("w-full flex-1 min-h-0 overflow-y-auto gap-2 q-pr-xs")
        step_footer = ui.row().classes("w-full items-center justify-end gap-2 q-pt-sm shrink-0")

        def _render_wizard() -> None:
            step = int(wizard["step"])  # type: ignore[arg-type]
            step_body.clear()
            step_footer.clear()

            if step == 1:
                with step_body:
                    with ui.row().classes("items-center gap-2 q-mb-xs"):
                        ui.badge("Step 1 / 2", color="primary")
                        ui.label("选择目录与自动探测").classes("text-subtitle2 font-semibold")
                    ui.label(
                        "选择本机项目目录，先只读探测 Git 仓库状态、本地分支与 "
                        ".codebuddy/ 资产（尚未落库）。"
                    ).classes("text-caption text-grey-7")

                    with ui.row().classes("w-full items-center gap-2 q-mt-xs"):
                        picked_path_lbl = ui.label(str(wizard["root_path"])).classes(
                            "flex-1 text-caption font-mono text-grey-8 "
                            "bg-grey-2 q-pa-xs rounded break-all"
                        )
                        picked_path_lbl.set_visibility(bool(str(wizard["root_path"]).strip()))

                        def _on_dir_selected(picked: Path) -> None:
                            wizard["root_path"] = str(picked)
                            picked_path_lbl.text = str(picked)
                            picked_path_lbl.set_visibility(True)
                            if not str(wizard["name"]).strip():
                                wizard["name"] = picked.name

                        ui.button(
                            "浏览目录",
                            icon="folder_open",
                            on_click=lambda: open_directory_picker(
                                initial_path=str(wizard["root_path"] or "").strip() or None,
                                title="选择要接入的项目目录",
                                on_select=_on_dir_selected,
                            ),
                        ).props("outline color=primary dense").classes("q-px-sm")

                    name_in = (
                        ui.input(
                            label="项目显示名称（可选）",
                            value=str(wizard["name"]),
                            placeholder="留空则使用目录名",
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
                    name_in.on_value_change(
                        lambda e: wizard.__setitem__("name", str(e.value or ""))
                    )

                with step_footer:
                    ui.button("取消", on_click=dlg.close).props("flat")

                    async def _probe_next() -> None:
                        raw_path = str(wizard["root_path"] or "").strip()
                        if not raw_path:
                            ui.notify("请输入项目根目录路径", type="warning")
                            return
                        try:
                            info = await service.probe_project_directory(raw_path)
                        except Exception as exc:
                            ui.notify(f"探测目录失败: {exc}", type="negative")
                            return
                        discovered = list(info["discovered_assets"])  # type: ignore[arg-type]
                        wizard["root_path"] = str(info["root_path"])
                        if not str(wizard["name"]).strip():
                            wizard["name"] = str(info["name"])
                        wizard["is_git_repo"] = bool(info["is_git_repo"])
                        wizard["current_branch"] = info["current_branch"]
                        wizard["local_branches"] = list(info["local_branches"])  # type: ignore[arg-type]
                        wizard["discovered_assets"] = discovered
                        wizard["selected_asset_ids"] = {link.id for link in discovered}
                        wizard["step"] = 2
                        _render_wizard()

                    ui.button(
                        "探测并下一步",
                        icon="arrow_forward",
                        on_click=_probe_next,
                    ).props("unelevated color=primary")
                return

            # Step 2: 确认识别结果、工作流模板与 Git 规范
            is_git = bool(wizard["is_git_repo"])
            discovered_assets: list[AssetLink] = list(wizard["discovered_assets"])  # type: ignore[arg-type]
            selected_ids: set[str] = wizard["selected_asset_ids"]  # type: ignore[assignment]
            current_branch = wizard["current_branch"]

            with step_body:
                with ui.row().classes("items-center gap-2 wrap"):
                    ui.badge("Step 2 / 2", color="primary")
                    ui.label("确认识别结果与规范").classes("text-subtitle2 font-semibold")
                    ui.badge(
                        "Git 仓库" if is_git else "非 Git 目录",
                        color="teal-7" if is_git else "blue-grey-6",
                    )
                    if is_git and current_branch:
                        ui.badge(f"当前分支: {current_branch}", color="indigo-7").props("outline")
                ui.label(str(wizard["root_path"])).classes(
                    "text-caption font-mono text-grey-7 break-all"
                )

                # 资产勾选区
                with ui.card().props("flat bordered").classes("w-full q-pa-sm bg-grey-1"):
                    ui.label(
                        f"发现 .codebuddy/ 资产（{len(discovered_assets)} 项，勾选要纳入链接的项）"
                    ).classes("text-caption font-semibold")
                    if not discovered_assets:
                        ui.label(
                            "未发现 .codebuddy/{rules,skills,agents} 资产，可导入后再手动添加。"
                        ).classes("text-caption text-grey-7")
                    else:
                        with ui.column().classes("w-full gap-1 max-h-36 overflow-auto"):
                            for link in discovered_assets:

                                def _toggle_asset(e, aid: str = link.id) -> None:
                                    if e.value:
                                        selected_ids.add(aid)
                                    else:
                                        selected_ids.discard(aid)

                                ui.checkbox(
                                    f"[{link.kind.value.upper()}] {link.id} ({link.rel_path})",
                                    value=link.id in selected_ids,
                                    on_change=_toggle_asset,
                                ).props("dense")

                template_sel = (
                    ui.select(
                        options={
                            "default_4": "默认 4 阶段（需求对齐 → 方案设计 → 自主实现 → 自动验收）",
                        },
                        value=str(wizard["template"]),
                        label="默认工作流模板",
                    )
                    .props("outlined dense")
                    .classes("w-full")
                )
                template_sel.on_value_change(
                    lambda e: wizard.__setitem__("template", str(e.value or "default_4"))
                )

                # Git 规范区（仅 Git 仓库展示）
                if is_git:
                    with ui.card().props("flat bordered").classes("w-full q-pa-sm gap-2"):
                        ui.label("Git 分支命名与 Commit 规范").classes(
                            "text-caption font-semibold text-teal-9"
                        )
                        preview_branch_lbl = ui.label("").classes(
                            "text-caption font-mono text-teal-8 bg-teal-1 q-px-sm q-py-xs rounded"
                        )
                        preview_commit_lbl = ui.label("").classes(
                            "text-caption font-mono text-indigo-8 bg-indigo-1 "
                            "q-px-sm q-py-xs rounded"
                        )

                        def _refresh_previews() -> None:
                            preview_branch_lbl.text = "分支示例: " + render_branch_name(
                                str(wizard["branch_template"]),
                                change_type="feat",
                                slug="example-task",
                            )
                            preview_commit_lbl.text = "Commit 示例: " + render_commit_message(
                                str(wizard["commit_template"]),
                                change_type="feat",
                                scope="module",
                                subject="新增示例功能",
                            )

                        branch_tpl_in = (
                            ui.input(
                                label=(
                                    "分支命名模板（支持 {type} {month} {yyyymm} {date} "
                                    "{slug} {ticket} {task_id}）"
                                ),
                                value=str(wizard["branch_template"]),
                            )
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        branch_tpl_in.on_value_change(
                            lambda e: (
                                wizard.__setitem__("branch_template", str(e.value or "")),
                                _refresh_previews(),
                            )
                        )

                        commit_tpl_in = (
                            ui.input(
                                label="Commit 模板（支持 {type} {scope} {subject} {ticket}）",
                                value=str(wizard["commit_template"]),
                            )
                            .props("outlined dense")
                            .classes("w-full")
                        )
                        commit_tpl_in.on_value_change(
                            lambda e: (
                                wizard.__setitem__("commit_template", str(e.value or "")),
                                _refresh_previews(),
                            )
                        )

                        with ui.row().classes("w-full gap-2 wrap"):
                            types_in = (
                                ui.input(
                                    label="允许的 type 列表（逗号分隔）",
                                    value=str(wizard["allowed_types_text"]),
                                )
                                .props("outlined dense")
                                .classes("flex-1 min-w-[220px]")
                            )
                            types_in.on_value_change(
                                lambda e: wizard.__setitem__(
                                    "allowed_types_text", str(e.value or "")
                                )
                            )

                            lang_sel = (
                                ui.select(
                                    options={"zh": "中文（zh）", "en": "英文（en）"},
                                    value=str(wizard["commit_language"] or "zh"),
                                    label="Commit 语言",
                                )
                                .props("outlined dense")
                                .classes("w-40")
                            )
                            lang_sel.on_value_change(
                                lambda e: wizard.__setitem__(
                                    "commit_language", str(e.value or "zh")
                                )
                            )
                        _refresh_previews()

                with ui.expansion("企业专有端点环境变量（可选）", icon="dns").classes("w-full"):
                    env_net_in = (
                        ui.input(
                            label="CODEBUDDY_INTERNET_ENVIRONMENT",
                            value=str(wizard["env_net"]),
                            placeholder="例如 internal",
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
                    env_net_in.on_value_change(
                        lambda e: wizard.__setitem__("env_net", str(e.value or ""))
                    )
                    env_url_in = (
                        ui.input(
                            label="CODEBUDDY_BASE_URL",
                            value=str(wizard["env_url"]),
                            placeholder="例如 https://<enterprise>.example.com/v2",
                        )
                        .props("outlined dense")
                        .classes("w-full")
                    )
                    env_url_in.on_value_change(
                        lambda e: wizard.__setitem__("env_url", str(e.value or ""))
                    )

            with step_footer:
                ui.button(
                    "上一步",
                    icon="arrow_back",
                    on_click=lambda: (wizard.__setitem__("step", 1), _render_wizard()),
                ).props("flat")

                async def _submit() -> None:
                    raw_path = str(wizard["root_path"] or "").strip()
                    if not raw_path:
                        ui.notify("项目目录路径不能为空", type="warning")
                        return
                    env_overrides: dict[str, str] = {}
                    if str(wizard["env_net"]).strip():
                        env_overrides["CODEBUDDY_INTERNET_ENVIRONMENT"] = str(
                            wizard["env_net"]
                        ).strip()
                    if str(wizard["env_url"]).strip():
                        env_overrides["CODEBUDDY_BASE_URL"] = str(wizard["env_url"]).strip()

                    chosen_assets = [link for link in discovered_assets if link.id in selected_ids]
                    allowed_types = [
                        t.strip() for t in str(wizard["allowed_types_text"]).split(",") if t.strip()
                    ] or ["feat", "fix", "refactor", "docs", "test", "chore"]
                    git_conv = GitConventionConfig(
                        branch_template=str(wizard["branch_template"]).strip()
                        or DEFAULT_BRANCH_TEMPLATE,
                        commit_template=str(wizard["commit_template"]).strip()
                        or "{type}({scope}): {subject}",
                        allowed_types=allowed_types,
                        commit_language=str(wizard["commit_language"] or "zh"),
                    )
                    try:
                        proj = await service.register_project(
                            raw_path,
                            name=str(wizard["name"]).strip() or None,
                            template=str(wizard["template"] or "default_4"),
                            env_overrides=env_overrides or None,
                            selected_asset_links=chosen_assets,
                            git_conventions=git_conv,
                        )
                        state.selected_project_id = proj.project_id
                        state.asset_reports[proj.project_id] = await service.verify_project_assets(
                            proj.project_id
                        )
                        await on_changed()
                        ui.notify(f"已导入项目：{proj.name}", type="positive")
                        dlg.close()
                    except Exception as exc:
                        ui.notify(f"导入项目失败: {exc}", type="negative")

                ui.button("确认导入项目", icon="create_new_folder", on_click=_submit).props(
                    "unelevated color=primary"
                )

        _render_wizard()

    dlg.open()


class SidebarPanel:
    """左侧多项目与多并行会话导航面板。"""

    def __init__(
        self,
        service: OrchestratorService,
        state: WorkbenchState,
        *,
        on_selection_changed: Callable[[], Awaitable[None]],
    ) -> None:
        self.service = service
        self.state = state
        self.on_selection_changed = on_selection_changed
        self._container: ui.column | None = None

    def mount(self) -> None:
        with ui.column().classes("w-full h-full q-pa-sm gap-2"):
            ui.button(
                "添加项目目录",
                icon="add",
                on_click=lambda: _open_add_project_dialog(
                    self.service,
                    self.state,
                    on_changed=self._refresh_all,
                ),
            ).props("unelevated color=primary").classes("w-full")

            ui.separator()
            self._container = ui.column().classes("w-full flex-1 overflow-auto gap-2")

    async def _refresh_all(self) -> None:
        await self.refresh()
        await self.on_selection_changed()

    async def refresh(self) -> None:
        if self._container is None:
            return

        projects = await self.service.list_projects()
        sessions_by_project: dict[str, list[TaskRecord]] = {}
        for proj in projects:
            sessions_by_project[proj.project_id] = await self.service.list_sessions(
                project_id=proj.project_id
            )
            if proj.project_id not in self.state.asset_reports:
                try:
                    self.state.asset_reports[
                        proj.project_id
                    ] = await self.service.verify_project_assets(proj.project_id)
                except Exception:
                    self.state.asset_reports[proj.project_id] = []

        # 自动兜底选中首个项目
        if projects and self.state.selected_project_id not in {p.project_id for p in projects}:
            self.state.selected_project_id = projects[0].project_id

        self._container.clear()
        with self._container:
            if not projects:
                with ui.column().classes("w-full items-center q-pa-md text-center gap-2"):
                    ui.icon("folder_open", size="36px", color="grey-5")
                    ui.label("尚未接入任何项目目录").classes("text-body2 text-grey-7")
                    ui.label("点击上方「+ 添加项目目录」开始编排工作流").classes(
                        "text-caption text-grey-6"
                    )
                return

            for proj in projects:
                self._render_project_item(proj, sessions_by_project.get(proj.project_id, []))

    def _render_project_item(self, proj: ProjectConfig, sessions: list[TaskRecord]) -> None:
        reports = self.state.asset_reports.get(proj.project_id)
        asset_text, asset_color = summarize_asset_reports(reports)
        is_expanded = proj.project_id == self.state.selected_project_id or len(sessions) > 0

        with ui.card().props("flat bordered").classes("w-full q-pa-none overflow-hidden"):
            # 项目头信息 + 配置/移除入口
            with ui.column().classes("w-full q-px-sm q-py-xs bg-grey-2 gap-1"):
                with ui.row().classes("w-full items-center justify-between no-wrap gap-1"):
                    with ui.row().classes("items-center gap-1 min-w-0 flex-1 no-wrap"):
                        ui.icon("folder", size="16px", color="primary")
                        ui.label(proj.name).classes("text-subtitle2 font-semibold truncate")

                    with ui.row().classes("items-center gap-0 shrink-0 no-wrap"):

                        async def _open_cfg(pid: str = proj.project_id) -> None:
                            await open_project_config_dialog(
                                self.service,
                                self.state,
                                pid,
                                on_saved=self._refresh_all,
                                on_deleted=self._refresh_all,
                            )

                        ui.button("配置", icon="settings", on_click=_open_cfg).props(
                            "flat dense size=xs color=grey-8"
                        )

                        def _open_del(p: ProjectConfig = proj) -> None:
                            open_delete_project_confirm_dialog(
                                self.service,
                                self.state,
                                p,
                                on_deleted=self._refresh_all,
                            )

                        ui.button(icon="delete_outline", on_click=_open_del).props(
                            "flat round dense size=xs color=negative"
                        ).tooltip("移除项目")

                with ui.row().classes("items-center gap-1 flex-wrap"):
                    ui.badge(
                        "Git" if proj.is_git_repo else "非Git",
                        color="teal-7" if proj.is_git_repo else "blue-grey-6",
                    ).props("outline")
                    ui.badge(asset_text, color=asset_color)

            # 折叠会话列表
            with (
                ui.expansion(
                    f"并行会话（{len(sessions)}）",
                    value=is_expanded,
                )
                .props("dense header-class='text-caption text-grey-8 q-px-sm'")
                .classes("w-full")
            ):
                with ui.column().classes("w-full q-px-xs q-pb-xs gap-1"):
                    if not sessions:
                        ui.label("暂无会话").classes("text-caption text-grey-6 q-px-sm q-py-xs")
                    for sess in sessions:
                        self._render_session_item(proj.project_id, sess)

                    async def _open_new_session_dialog(p: ProjectConfig = proj) -> None:
                        cur_git_br: str | None = None
                        local_branches: list[str] = []
                        if p.is_git_repo:
                            try:
                                (
                                    cur_git_br,
                                    local_branches,
                                ) = await self.service.get_project_branches(p.project_id)
                            except Exception:
                                cur_git_br, local_branches = None, []
                        try:
                            global_eps = await self.service.list_endpoint_profiles()
                        except Exception:
                            global_eps = []

                        default_local = (
                            cur_git_br
                            if cur_git_br and cur_git_br in local_branches
                            else (local_branches[0] if local_branches else None)
                        )
                        br_cfg: dict[str, str | None] = {
                            "strategy": BranchStrategy.NEW_BRANCH.value,
                            "base_branch": default_local,
                            "new_branch_name": "",
                            "merge_target_branch": default_local,
                        }
                        ref_checks: dict[str, ui.checkbox] = {}

                        with (
                            ui.dialog() as nsdlg,
                            ui.card()
                            .style("width: min(560px, 94vw); max-width: 94vw; max-height: 86vh;")
                            .classes("flex flex-col no-wrap overflow-hidden q-pa-md gap-2"),
                        ):
                            with ui.row().classes("w-full items-center justify-between shrink-0"):
                                ui.label(f"新建运行会话 · {p.name}").classes(
                                    "text-subtitle1 font-semibold"
                                )
                                ui.button(icon="close", on_click=nsdlg.close).props(
                                    "flat round dense"
                                )

                            with ui.column().classes(
                                "w-full flex-1 min-h-0 overflow-y-auto gap-3 q-pr-xs"
                            ):
                                title_in = (
                                    ui.input(
                                        label="会话标题（可选）",
                                        placeholder="留空则默认「新会话」，可在对话中自动更新",
                                    )
                                    .props("outlined dense autofocus")
                                    .classes("w-full")
                                )

                                # Git 分支策略与目标分支（进入写阶段即锁定，新建时定好）
                                if p.is_git_repo:
                                    with (
                                        ui.card()
                                        .props("flat bordered")
                                        .classes("w-full q-pa-sm gap-2")
                                    ):
                                        ui.label("Git 分支策略").classes(
                                            "text-caption font-semibold text-grey-9"
                                        )
                                        br_opts = {b: b for b in local_branches}
                                        br_dyn = ui.column().classes("w-full gap-2")

                                        def _render_br_fields() -> None:
                                            br_dyn.clear()
                                            with br_dyn:
                                                if (
                                                    br_cfg["strategy"]
                                                    == BranchStrategy.NEW_BRANCH.value
                                                ):
                                                    if br_opts:
                                                        b_val = br_cfg["base_branch"]
                                                        if b_val not in br_opts:
                                                            b_val = next(iter(br_opts))
                                                            br_cfg["base_branch"] = b_val
                                                        b_sel = (
                                                            ui.select(
                                                                options=br_opts,
                                                                value=b_val,
                                                                label="基线分支",
                                                            )
                                                            .props("outlined dense")
                                                            .classes("w-full")
                                                        )
                                                        b_sel.on_value_change(
                                                            lambda e: br_cfg.__setitem__(
                                                                "base_branch",
                                                                str(e.value or "") or None,
                                                            )
                                                        )
                                                    t_in = (
                                                        ui.input(
                                                            label="目标新分支名（留空自动生成）",
                                                            value=br_cfg["new_branch_name"] or "",
                                                            placeholder="例如 feat/example-task",
                                                        )
                                                        .props("outlined dense")
                                                        .classes("w-full")
                                                    )
                                                    t_in.on_value_change(
                                                        lambda e: br_cfg.__setitem__(
                                                            "new_branch_name",
                                                            str(e.value or ""),
                                                        )
                                                    )
                                                elif br_opts:
                                                    m_val = br_cfg["merge_target_branch"]
                                                    if m_val not in br_opts:
                                                        m_val = next(iter(br_opts))
                                                        br_cfg["merge_target_branch"] = m_val
                                                    m_sel = (
                                                        ui.select(
                                                            options=br_opts,
                                                            value=m_val,
                                                            label="目标既定分支",
                                                        )
                                                        .props("outlined dense")
                                                        .classes("w-full")
                                                    )
                                                    m_sel.on_value_change(
                                                        lambda e: br_cfg.__setitem__(
                                                            "merge_target_branch",
                                                            str(e.value or "") or None,
                                                        )
                                                    )

                                        strat_sel = (
                                            ui.select(
                                                options={
                                                    BranchStrategy.NEW_BRANCH.value: (
                                                        "新建分支（按项目模板生成）"
                                                    ),
                                                    BranchStrategy.MERGE_INTO_EXISTING.value: (
                                                        "合入既定分支（隔离 worktree）"
                                                    ),
                                                },
                                                value=str(br_cfg["strategy"]),
                                                label="分支策略",
                                                on_change=lambda e: (
                                                    br_cfg.__setitem__(
                                                        "strategy",
                                                        str(
                                                            e.value
                                                            or BranchStrategy.NEW_BRANCH.value
                                                        ),
                                                    ),
                                                    _render_br_fields(),
                                                ),
                                            )
                                            .props("outlined dense")
                                            .classes("w-full")
                                        )
                                        _render_br_fields()

                                # 只读参考仓库（策略 A：默认全勾选，可按需取消）
                                if p.reference_repos:
                                    with (
                                        ui.card()
                                        .props("flat bordered")
                                        .classes("w-full q-pa-sm gap-1")
                                    ):
                                        ui.label("挂载只读参考仓库").classes(
                                            "text-caption font-semibold text-grey-9"
                                        )
                                        for ref in p.reference_repos:
                                            with ui.row().classes(
                                                "w-full items-center gap-2 no-wrap"
                                            ):
                                                chk = ui.checkbox(value=True).props("dense")
                                                ref_checks[ref.id] = chk
                                                ui.badge(ref.alias, color="cyan-8")
                                                if ref.enable_lsp:
                                                    ui.badge("只读 LSP", color="indigo-7").props(
                                                        "outline"
                                                    )
                                                if ref.purpose:
                                                    ui.label(ref.purpose).classes(
                                                        "text-caption text-grey-7 truncate flex-1"
                                                    )

                                # 数据库环境（仅项目配置了 DB 时展示）
                                db_prof_sel: ui.select | None = None
                                db_mode_sel: ui.select | None = None
                                selectable_dbs = [
                                    d for d in p.db_profiles if d.env_tier != DbEnvTier.PROD_BLOCKED
                                ]
                                if selectable_dbs:
                                    with (
                                        ui.card()
                                        .props("flat bordered")
                                        .classes("w-full q-pa-sm gap-2")
                                    ):
                                        ui.label("数据库环境（可选）").classes(
                                            "text-caption font-semibold text-grey-9"
                                        )
                                        db_opts = {"__none__": "不连接数据库"}
                                        for d in selectable_dbs:
                                            db_opts[d.profile_id] = (
                                                f"{d.label} ({d.env_tier.value})"
                                            )
                                        db_prof_sel = (
                                            ui.select(
                                                options=db_opts,
                                                value="__none__",
                                                label="数据库环境",
                                            )
                                            .props("dense outlined")
                                            .classes("w-full")
                                        )
                                        db_mode_sel = (
                                            ui.select(
                                                options={
                                                    DbAccessMode.SCHEMA_ONLY.value: (
                                                        "仅表结构 (schema_only)"
                                                    ),
                                                    DbAccessMode.READONLY_ROWS.value: (
                                                        "受限只读查询 (readonly_rows)"
                                                    ),
                                                },
                                                value=DbAccessMode.SCHEMA_ONLY.value,
                                                label="会话数据粒度",
                                            )
                                            .props("dense outlined")
                                            .classes("w-full")
                                        )

                                # 高级选项（默认折叠）：端点与模型覆盖
                                ep_sel: ui.select | None = None
                                model_in: ui.input | None = None
                                with (
                                    ui.expansion("高级选项（端点 / 模型覆盖）", icon="tune")
                                    .props("dense")
                                    .classes("w-full border rounded")
                                ):
                                    with ui.column().classes("w-full q-pa-sm gap-2"):
                                        if global_eps:
                                            ep_opts = {"__inherit__": "继承项目 / 全局默认"}
                                            for ep in global_eps:
                                                ep_opts[ep.endpoint_id] = (
                                                    f"{ep.name} ({ep.internet_env})"
                                                )
                                            ep_sel = (
                                                ui.select(
                                                    options=ep_opts,
                                                    value="__inherit__",
                                                    label="SDK 端点",
                                                )
                                                .props("dense outlined")
                                                .classes("w-full")
                                            )
                                        model_in = (
                                            ui.input(
                                                label="模型覆盖（留空继承端点默认）",
                                                placeholder="可选，也可在会话设置中选择",
                                            )
                                            .props("dense outlined clearable")
                                            .classes("w-full")
                                        )

                            with ui.row().classes("w-full justify-end gap-2 shrink-0"):
                                ui.button("取消", on_click=nsdlg.close).props("flat")

                                async def _confirm_create() -> None:
                                    try:
                                        sess_title = str(title_in.value or "").strip() or "新会话"
                                        task = await self.service.create_session(
                                            p.project_id,
                                            title=sess_title,
                                        )
                                        if p.is_git_repo:
                                            chosen_st = BranchStrategy(str(strat_sel.value))
                                            if chosen_st == BranchStrategy.NEW_BRANCH:
                                                base_b = (
                                                    br_cfg["base_branch"] or ""
                                                ).strip() or cur_git_br
                                                target_b = (
                                                    br_cfg["new_branch_name"] or ""
                                                ).strip() or None
                                            else:
                                                base_b = None
                                                target_b = (
                                                    br_cfg["merge_target_branch"] or ""
                                                ).strip() or None
                                            if (
                                                target_b
                                                or base_b
                                                or chosen_st != (BranchStrategy.NEW_BRANCH)
                                            ):
                                                await self.service.update_session_branch_config(
                                                    task.task_id,
                                                    branch_strategy=chosen_st,
                                                    target_branch=target_b,
                                                    base_branch=base_b,
                                                )
                                        if ref_checks:
                                            selected_refs = [
                                                rid for rid, c in ref_checks.items() if c.value
                                            ]
                                            await self.service.update_session_reference_repos(
                                                task.task_id, selected_refs
                                            )
                                        if db_prof_sel is not None and db_mode_sel is not None:
                                            raw_pid = str(db_prof_sel.value or "__none__")
                                            if raw_pid != "__none__":
                                                raw_mode = DbAccessMode(
                                                    str(
                                                        db_mode_sel.value
                                                        or DbAccessMode.SCHEMA_ONLY.value
                                                    )
                                                )
                                                await self.service.update_session_db_binding(
                                                    task.task_id,
                                                    profile_id=raw_pid,
                                                    access_mode=raw_mode,
                                                )
                                        if ep_sel is not None:
                                            raw_ep = str(ep_sel.value or "__inherit__")
                                            if raw_ep != "__inherit__":
                                                await self.service.update_session_endpoint(
                                                    task.task_id, raw_ep
                                                )
                                        if model_in is not None:
                                            raw_m = str(model_in.value or "").strip()
                                            if raw_m:
                                                await self.service.update_session_model(
                                                    task.task_id, raw_m
                                                )
                                        nsdlg.close()
                                        self.state.selected_project_id = p.project_id
                                        self.state.selected_task_id = task.task_id
                                        await self._refresh_all()
                                    except Exception as exc:
                                        ui.notify(f"创建会话失败: {exc}", type="negative")

                                ui.button("创建并开始", icon="add", on_click=_confirm_create).props(
                                    "unelevated color=primary"
                                )

                        nsdlg.open()

                    ui.button(
                        "新建并行会话",
                        icon="add",
                        on_click=_open_new_session_dialog,
                    ).props("flat dense size=sm color=primary").classes("w-full q-mt-xs")

    def _render_session_item(self, project_id: str, sess: TaskRecord) -> None:
        is_active = self.state.selected_task_id == sess.task_id
        status_label, status_color = TASK_STATUS_META.get(sess.status, (sess.status.value, "grey"))
        stage_name = sess.current_stage.name if sess.current_stage else "全部完成"

        card_classes = "w-full q-pa-xs cursor-pointer rounded border " + (
            "bg-blue-1 border-blue-4" if is_active else "bg-white hover:bg-grey-1"
        )

        async def _select() -> None:
            self.state.selected_project_id = project_id
            self.state.selected_task_id = sess.task_id
            await self._refresh_all()

        with ui.element("div").classes(card_classes).on("click", _select):
            with ui.row().classes("w-full items-center justify-between no-wrap gap-1"):
                ui.label(sess.title).classes("text-body2 font-medium truncate flex-1")
                ui.badge(status_label, color=status_color).props("dense")
            with ui.row().classes("w-full items-center justify-between text-caption text-grey-7"):
                ui.label(f"阶段: {stage_name}").classes("truncate")
                if sess.branch_name:
                    ui.label(sess.branch_name.removeprefix("autodeme/")).classes(
                        "font-mono text-teal-8"
                    )
