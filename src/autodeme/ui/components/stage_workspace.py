"""以对话为主的阶段主工作区与右侧可折叠工程细节抽屉（严格通过 OrchestratorService 交互）。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path

from nicegui import ui

from autodeme.attachments import ParsedAttachment, parse_attachment
from autodeme.models import (
    BranchStrategy,
    ProjectConfig,
    Receipt,
    StageMode,
    TaskRecord,
    TaskStatus,
)
from autodeme.ui.components.dir_picker import open_project_path_picker
from autodeme.ui.state import (
    RECEIPT_KIND_META,
    STAGE_MODE_LABELS,
    TASK_STATUS_META,
    WorkbenchState,
    get_stage_agent_display_name,
)
from autodeme.workflow.machine import DEFAULT_SESSION_TITLES, OrchestratorService

SAFETY_BOUNDARY_SUMMARY = "项目工作区 + 跨平台临时目录；项目外与 .git 自动拦截"


def _open_code_dialog(
    title: str,
    content: str,
    *,
    language: str = "diff",
    wrap_lines: bool = True,
) -> None:
    with (
        ui.dialog() as dlg,
        ui.card().style("width: min(920px, 95vw); max-width: 95vw;").classes("q-pa-md gap-2"),
    ):
        with ui.row().classes("w-full items-center justify-between gap-2"):
            ui.label(title).classes("text-subtitle1 font-semibold truncate flex-1")
            wrap_switch = ui.switch("自动换行", value=wrap_lines).props("dense")
            ui.button(icon="close", on_click=dlg.close).props("flat round dense")
        if content.strip():
            code_el = ui.code(content, language=language).classes(
                "w-full max-h-[70vh] overflow-auto" + (" autodeme-code-wrap" if wrap_lines else "")
            )

            def _toggle_wrap(e) -> None:
                if e.value:
                    code_el.classes(add="autodeme-code-wrap")
                else:
                    code_el.classes(remove="autodeme-code-wrap")

            wrap_switch.on_value_change(_toggle_wrap)
        else:
            ui.label("暂无内容可展示。").classes("text-grey-7 q-py-md")
        with ui.row().classes("w-full justify-end q-mt-xs"):
            ui.button("关闭", on_click=dlg.close).props("flat")
    dlg.open()


def _diff_status_color(status: str) -> str:
    if status == "A":
        return "positive"
    if status == "??":
        return "info"
    if status == "D":
        return "negative"
    return "warning"


def _normalize_diff_entries(entries: list) -> list[tuple[str, str, str]]:
    normalized: list[tuple[str, str, str]] = []
    for entry in entries:
        if isinstance(entry, dict):
            file_path = str(entry.get("path") or entry.get("file_path") or "unknown")
            st = str(entry.get("status") or "M")
            diff_text = str(entry.get("diff") or entry.get("diff_text") or "")
        elif isinstance(entry, tuple) and len(entry) >= 3:
            file_path, st, diff_text = str(entry[0]), str(entry[1]), str(entry[2])
        else:
            file_path = str(getattr(entry, "path", None) or getattr(entry, "file_path", "unknown"))
            st = str(getattr(entry, "status", "M"))
            diff_text = str(getattr(entry, "diff", None) or getattr(entry, "diff_text", ""))
        normalized.append((file_path, st, diff_text))
    return normalized


async def _open_multi_file_diff_dialog(
    service: OrchestratorService,
    session: TaskRecord,
) -> None:
    """打开「左侧文件清单 + 右侧单文件 Diff」双栏大弹窗。"""
    items: list[tuple[str, str, str]] = []
    if hasattr(service, "get_workspace_file_diffs"):
        try:
            raw_entries = await service.get_workspace_file_diffs(session.task_id)
            items = _normalize_diff_entries(list(raw_entries))
        except Exception as exc:
            ui.notify(f"读取按文件 Diff 失败: {exc}", type="warning")

    if not items:
        try:
            fallback_diff = await service.get_session_diff(session.task_id)
            if fallback_diff and fallback_diff.strip():
                items = [("全部变更 (merged)", "M", fallback_diff)]
        except Exception as exc:
            ui.notify(f"读取改动 Diff 失败: {exc}", type="negative")

    selected: dict[str, int] = {"idx": 0}
    wrap_state: dict[str, bool] = {"on": True}
    filter_state: dict[str, str] = {"kw": ""}

    with (
        ui.dialog() as dlg,
        ui.card()
        .style("width: min(1240px, 95vw); max-width: 95vw; height: 82vh;")
        .classes("flex flex-col no-wrap overflow-hidden q-pa-md gap-2"),
    ):
        with ui.row().classes("w-full items-center justify-between gap-2 shrink-0"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("difference", color="primary", size="22px")
                ui.label(f"改动 Diff 审阅 · {session.title}").classes(
                    "text-subtitle1 font-semibold"
                )
                ui.badge(f"{len(items)} 个文件", color="blue-grey-7").props("outline")
            with ui.row().classes("items-center gap-2"):
                wrap_switch = ui.switch("自动换行", value=True).props("dense")
                ui.button(icon="close", on_click=dlg.close).props("flat round dense")

        if not items:
            with ui.column().classes("w-full flex-1 items-center justify-center text-grey-6"):
                ui.icon("check_circle_outline", size="40px")
                ui.label("当前工作区暂无文件变更。").classes("text-body2 q-mt-xs")
        else:
            with ui.row().classes("w-full flex-1 min-h-0 no-wrap gap-3"):
                # 左侧文件清单
                with ui.column().classes(
                    "w-[280px] shrink-0 h-full no-wrap border rounded q-pa-xs gap-1 bg-grey-1"
                ):
                    filter_in = (
                        ui.input(placeholder="按文件路径过滤...")
                        .props("dense outlined clearable")
                        .classes("w-full shrink-0 bg-white")
                    )
                    file_list_col = ui.column().classes(
                        "w-full flex-1 min-h-0 overflow-y-auto gap-1 q-pr-xs"
                    )

                # 右侧单文件 Diff 预览区
                right_col = ui.column().classes(
                    "flex-1 min-w-0 h-full no-wrap border rounded q-pa-sm gap-2 bg-white"
                )

                def _render_right() -> None:
                    right_col.clear()
                    idx = selected["idx"]
                    if idx < 0 or idx >= len(items):
                        return
                    fpath, st, diff_text = items[idx]
                    with right_col:
                        with ui.row().classes(
                            "w-full items-center gap-2 shrink-0 no-wrap q-pb-xs border-b"
                        ):
                            ui.badge(st, color=_diff_status_color(st))
                            ui.label(fpath).classes(
                                "text-caption font-mono font-medium text-grey-9 break-all flex-1"
                            )
                        ui.code(diff_text or "# 无文本差异", language="diff").classes(
                            "w-full flex-1 min-h-0 overflow-auto"
                            + (" autodeme-code-wrap" if wrap_state["on"] else "")
                        )

                def _render_left() -> None:
                    file_list_col.clear()
                    kw = filter_state["kw"].strip().lower()
                    with file_list_col:
                        for i, (fpath, st, _diff) in enumerate(items):
                            if kw and kw not in fpath.lower():
                                continue
                            is_active = i == selected["idx"]
                            row_cls = "w-full q-pa-xs rounded cursor-pointer border " + (
                                "bg-blue-1 border-blue-4"
                                if is_active
                                else "bg-white border-transparent hover:bg-grey-2"
                            )

                            def _pick(target_idx: int = i) -> None:
                                selected["idx"] = target_idx
                                _render_left()
                                _render_right()

                            with ui.element("div").classes(row_cls).on("click", _pick):
                                with ui.row().classes("w-full items-center gap-2 no-wrap"):
                                    ui.badge(st, color=_diff_status_color(st)).props("dense")
                                    ui.label(fpath).classes(
                                        "text-caption font-mono truncate flex-1"
                                    )

                def _on_filter(e) -> None:
                    filter_state["kw"] = str(e.value or "")
                    _render_left()

                def _on_wrap(e) -> None:
                    wrap_state["on"] = bool(e.value)
                    _render_right()

                filter_in.on_value_change(_on_filter)
                wrap_switch.on_value_change(_on_wrap)
                _render_left()
                _render_right()

        with ui.row().classes("w-full justify-end shrink-0"):
            ui.button("关闭", on_click=dlg.close).props("flat size=sm")
    dlg.open()


class StageWorkspacePanel:
    """主工作区 + 工程细节抽屉视图控制器。"""

    def __init__(
        self,
        service: OrchestratorService,
        state: WorkbenchState,
        *,
        on_data_changed: Callable[[], Awaitable[None]],
        on_toggle_details: Callable[[], None],
    ) -> None:
        self.service = service
        self.state = state
        self.on_data_changed = on_data_changed
        self.on_toggle_details = on_toggle_details
        self._main_container: ui.column | None = None
        self._details_container: ui.column | None = None
        self._background_tasks: set[asyncio.Task[object]] = set()
        self._pending_attachments: dict[str, list[ParsedAttachment]] = {}

    def mount_main(self) -> None:
        self._main_container = ui.column().classes("w-full h-full q-px-md q-pt-sm q-pb-xs gap-2")

    def mount_details(self) -> None:
        self._details_container = ui.column().classes("w-full h-full q-pa-md gap-3 overflow-auto")

    async def refresh(self) -> None:
        if self._main_container is None:
            return

        self._global_endpoints: list = []
        session: TaskRecord | None = None
        project: ProjectConfig | None = None
        if self.state.selected_task_id:
            try:
                session = await self.service.get_session(self.state.selected_task_id)
                if session.project_id:
                    project = await self.service.get_project(session.project_id)
            except KeyError:
                self.state.selected_task_id = None
        self._global_endpoints = await self.service.list_endpoint_profiles()

        self._main_container.clear()
        with self._main_container:
            if session is None or project is None:
                self._render_empty_state()
            else:
                self._render_session_workspace(project, session)

        if self._details_container is not None:
            self._details_container.clear()
            with self._details_container:
                self._render_details_drawer(project, session)

    def _render_empty_state(self) -> None:
        with ui.column().classes("w-full items-center justify-center q-pa-xl text-center gap-3"):
            ui.icon("hub", size="56px", color="primary")
            ui.label("autodeme · 受控开发工作流工作台").classes("text-h5 font-semibold")
            ui.label(
                "请在左侧添加项目目录并选择或新建并行会话。每个阶段拥有独立隔离会话、渐进式披露上下文与可判定出口闸门。"
            ).classes("text-body2 text-grey-7 max-w-[560px]")
            with ui.row().classes("gap-3 q-mt-sm wrap justify-center"):
                for icon, title, desc in [
                    ("layers_clear", "一节点一 Session", "彻底隔绝跨阶段记忆漂移与上下文污染"),
                    (
                        "account_tree",
                        "自定义阶段流水线",
                        "自由编排只读对话、自主实施、硬闸门与授权提交",
                    ),
                    (
                        "security",
                        "运行时硬边界",
                        "PreToolUse 路径拦截 + Git Worktree / 非Git备份隔离",
                    ),
                ]:
                    with ui.card().props("flat bordered").classes("w-60 q-pa-md text-left"):
                        ui.icon(icon, color="primary", size="24px")
                        ui.label(title).classes("text-subtitle2 font-semibold q-mt-xs")
                        ui.label(desc).classes("text-caption text-grey-7 q-mt-xs")

    def _render_session_workspace(self, project: ProjectConfig, session: TaskRecord) -> None:
        is_busy = session.task_id in self.state.busy_task_ids
        stage = session.current_stage
        status_label, status_color = TASK_STATUS_META.get(
            session.status, (session.status.value, "grey")
        )
        # 解析当前正在查看的阶段（默认当前阶段；已完成会话默认最后阶段）
        max_viewable_idx = (
            len(session.stages) - 1
            if session.status == TaskStatus.DONE
            else min(session.current_stage_index, len(session.stages) - 1)
        )
        saved_view_id = self.state.viewed_stage_by_task.get(session.task_id)
        viewed_stage = next(
            (
                st
                for idx, st in enumerate(session.stages)
                if st.id == saved_view_id and idx <= max_viewable_idx
            ),
            None,
        )
        if viewed_stage is None:
            if stage is not None:
                viewed_stage = stage
            elif session.stages:
                viewed_stage = session.stages[-1]
            if viewed_stage is not None:
                self.state.viewed_stage_by_task.pop(session.task_id, None)
        is_viewing_history = bool(
            viewed_stage is not None
            and (
                session.status == TaskStatus.DONE
                or (stage is not None and viewed_stage.id != stage.id)
            )
        )

        # 阶段级弹窗方法（就近挂载在历史阶段提示条或当前产物卡上）
        def _open_patch_dialog(tid: str = session.task_id) -> None:
            with (
                ui.dialog() as pdlg,
                ui.card().style("width: min(500px, 92vw); max-width: 92vw;"),
            ):
                ui.label("原地小修微调").classes("text-subtitle1 font-semibold")
                ui.label("不退回上游、不换分支、改完自动重跑验收闸门。").classes(
                    "text-caption text-grey-7"
                )
                instr_in = (
                    ui.textarea(
                        label="小改动指令",
                        placeholder="描述需要原地微调的具体点...",
                    )
                    .props("outlined dense autogrow rows=3 autofocus")
                    .classes("w-full q-mt-sm")
                )
                with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
                    ui.button("取消", on_click=pdlg.close).props("flat")

                    async def _confirm_patch() -> None:
                        instr = str(instr_in.value or "").strip()
                        if not instr:
                            ui.notify("请输入小改动指令", type="warning")
                            return
                        pdlg.close()
                        self.state.busy_task_ids.add(tid)
                        await self.refresh()
                        try:
                            patch_gates = None
                            if project and project.acceptance_commands:
                                patch_gates = self.service._build_acceptance_command_gates(
                                    task_id=tid,
                                    commands=project.acceptance_commands,
                                )
                            updated = await self.service.apply_patch_turn(
                                tid, instr, gates=patch_gates
                            )
                            if updated.status in {
                                TaskStatus.BLOCKED,
                                TaskStatus.WAITING_INPUT,
                                TaskStatus.FAILED,
                            }:
                                patch_err = updated.error_message or updated.status.value
                                ui.notify(f"小修执行受阻: {patch_err}", type="warning")
                            else:
                                ui.notify("原地小修已完成", type="positive")
                        except Exception as exc:
                            ui.notify(f"原地小修失败: {exc}", type="negative")
                        finally:
                            self.state.busy_task_ids.discard(tid)
                            await self.on_data_changed()

                    ui.button("执行微调", on_click=_confirm_patch).props(
                        "unelevated color=deep-purple-6"
                    )
            pdlg.open()

        def _open_rewind_dialog(
            target_stage_id: str | None = None,
            tid: str = session.task_id,
            cur_idx: int = session.current_stage_index,
            all_stages: list = session.stages,
        ) -> None:
            max_idx = len(all_stages) - 1 if session.status == TaskStatus.DONE else cur_idx
            upstream_opts = {
                st.id: f"{idx + 1}. {st.name}"
                for idx, st in enumerate(all_stages)
                if idx <= max_idx
            }
            default_target = (
                target_stage_id
                if (target_stage_id and target_stage_id in upstream_opts)
                else next(iter(upstream_opts), "")
            )
            with (
                ui.dialog() as rwdlg,
                ui.card().style("width: min(520px, 92vw); max-width: 92vw;"),
            ):
                ui.label("回退至此阶段重做").classes("text-subtitle1 font-semibold")
                target_sel = (
                    ui.select(
                        options=upstream_opts,
                        value=default_target,
                        label="目标阶段",
                    )
                    .props("outlined dense")
                    .classes("w-full q-mt-xs")
                )
                reason_in = (
                    ui.input(
                        label="回退原因",
                        placeholder="例如：需要调整方案接口定义",
                    )
                    .props("outlined dense")
                    .classes("w-full q-mt-xs")
                )
                ui.label("Worktree 策略").classes("text-caption font-medium text-grey-8 q-mt-sm")
                policy_radio = ui.radio(
                    options={
                        "keep_changes": "保留已写代码，增量对齐（推荐）",
                        "reset_to_base": "重置到基线重来（自动创建隐藏归档 ref 防误丢）",
                    },
                    value="keep_changes",
                ).classes("w-full")
                with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
                    ui.button("取消", on_click=rwdlg.close).props("flat")

                    async def _confirm_rewind() -> None:
                        chosen_stage = str(target_sel.value or "")
                        if not chosen_stage:
                            ui.notify("请选择目标阶段", type="warning")
                            return
                        try:
                            await self.service.rewind_to_stage(
                                tid,
                                chosen_stage,
                                reason=str(reason_in.value or "").strip(),
                                worktree_policy=str(policy_radio.value or "keep_changes"),
                            )
                            self.state.viewed_stage_by_task.pop(tid, None)
                            rwdlg.close()
                            ui.notify("已回退至目标阶段并升级修订版", type="info")
                            await self.on_data_changed()
                        except Exception as exc:
                            ui.notify(f"回退失败: {exc}", type="negative")

                    ui.button("确认回退", on_click=_confirm_rewind).props(
                        "unelevated color=orange-8"
                    )
            rwdlg.open()

        def _open_reset_stage_dialog(
            st_obj=stage,
            tid: str = session.task_id,
        ) -> None:
            if st_obj is None:
                return
            st_id = st_obj.id
            st_name = st_obj.name
            is_write = st_obj.mode == StageMode.AUTONOMOUS_WRITE
            hint = (
                "将把本阶段旧代码自动归档到隐藏 ref 并重置工作区到基点，"
                "上游已冻结的需求/方案产物完全保留。"
                if is_write
                else "将归档当前阶段旧产物并清空本阶段草稿，保留上游所有已冻结产物与当前代码。"
            )
            with (
                ui.dialog() as rsdlg,
                ui.card().classes("w-[460px] max-w-[92vw] gap-3"),
            ):
                ui.label(f"重置本阶段：{st_name}").classes("text-subtitle1 font-semibold")
                ui.label(hint).classes("text-body2 text-grey-7")
                rs_reason = (
                    ui.input(
                        label="重置原因（可选）",
                        placeholder="例如：本阶段结果不满意，基于上游设计重跑",
                    )
                    .props("outlined dense")
                    .classes("w-full")
                )
                with ui.row().classes("w-full justify-end gap-2"):
                    ui.button("取消", on_click=rsdlg.close).props("flat")

                    async def _confirm_reset() -> None:
                        try:
                            await self.service.reset_and_rerun_stage(
                                tid,
                                st_id,
                                reason=str(rs_reason.value or "").strip()
                                or f"重置阶段 {st_name} 并重跑",
                            )
                            self.state.viewed_stage_by_task.pop(tid, None)
                            rsdlg.close()
                            ui.notify(f"已重置阶段「{st_name}」并升级修订版", type="info")
                            await self.on_data_changed()
                        except Exception as exc:
                            ui.notify(f"重置失败: {exc}", type="negative")

                    ui.button("确认重置", on_click=_confirm_reset).props(
                        "unelevated color=deep-orange-7"
                    )
            rsdlg.open()

        # 1. 顶部紧凑双栏 Header（吸顶固定，不再占 3 行）
        with (
            ui.card()
            .props("flat bordered")
            .classes("w-full q-pa-sm q-px-md shrink-0 bg-white")
            .style("position: sticky; top: 50px; z-index: 15;")
        ):
            with ui.row().classes("w-full items-center justify-between gap-2 wrap"):
                with ui.row().classes("items-center gap-2"):
                    ui.label(session.title).classes("text-h6 font-semibold")

                    def _open_rename_dialog(
                        tid: str = session.task_id,
                        cur_title: str = session.title,
                    ) -> None:
                        with (
                            ui.dialog() as rdlg,
                            ui.card().style("width: min(440px, 92vw); max-width: 92vw;"),
                        ):
                            ui.label("重命名会话").classes("text-subtitle1 font-semibold")
                            title_in = (
                                ui.input(label="会话标题", value=cur_title)
                                .props("outlined dense autofocus")
                                .classes("w-full q-mt-xs")
                            )
                            with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
                                ui.button("取消", on_click=rdlg.close).props("flat")

                                async def _save_title() -> None:
                                    new_t = str(title_in.value or "").strip()
                                    if not new_t:
                                        ui.notify("会话标题不能为空", type="warning")
                                        return
                                    try:
                                        await self.service.rename_session(tid, new_t)
                                        rdlg.close()
                                        await self.on_data_changed()
                                    except Exception as exc:
                                        ui.notify(f"重命名失败: {exc}", type="negative")

                                ui.button("保存", on_click=_save_title).props(
                                    "unelevated color=primary"
                                )
                        rdlg.open()

                    ui.button(icon="edit", on_click=_open_rename_dialog).props(
                        "flat round dense size=sm color=grey-7"
                    ).tooltip("重命名会话")
                    ui.badge(status_label, color=status_color)
                    ui.badge(f"v{session.current_revision}", color="indigo-7").props("outline")
                    if session.patch_count > 0:
                        ui.badge(f"微调 {session.patch_count} 次", color="deep-purple-6").props(
                            "outline"
                        )
                    if is_busy:
                        ui.spinner(size="sm", color="primary")
                        ui.label("正在后台执行...").classes("text-caption text-primary")
                with ui.row().classes("items-center gap-2 wrap"):
                    can_pause_or_cancel = session.status in {
                        TaskStatus.QUEUED,
                        TaskStatus.PLANNING,
                        TaskStatus.AWAITING_APPROVAL,
                        TaskStatus.FROZEN,
                        TaskStatus.IMPLEMENTING,
                        TaskStatus.VERIFYING,
                        TaskStatus.WAITING_INPUT,
                        TaskStatus.BLOCKED,
                    }

                    if session.status == TaskStatus.PAUSED:

                        async def _on_resume(tid: str = session.task_id) -> None:
                            try:
                                await self.service.resume_session(tid)
                                ui.notify("会话已恢复，可在新 Session 中继续", type="positive")
                                await self.on_data_changed()
                            except Exception as exc:
                                ui.notify(f"恢复会话失败: {exc}", type="negative")

                        ui.button(
                            "继续恢复",
                            icon="play_arrow",
                            on_click=_on_resume,
                        ).props("unelevated dense size=sm color=positive")

                    if can_pause_or_cancel:

                        async def _on_pause(tid: str = session.task_id) -> None:
                            try:
                                await self.service.pause_session(tid)
                                ui.notify("会话已暂停，已写代码已保留", type="info")
                                await self.on_data_changed()
                            except Exception as exc:
                                ui.notify(f"暂停会话失败: {exc}", type="negative")

                        ui.button(
                            "暂停",
                            icon="pause",
                            on_click=_on_pause,
                        ).props("outline dense size=sm color=amber-9")

                        def _open_cancel_dialog(
                            tid: str = session.task_id,
                            is_git: bool = project.is_git_repo,
                            has_wt: bool = bool(session.worktree_path),
                        ) -> None:
                            with (
                                ui.dialog() as cdlg,
                                ui.card().style("width: min(440px, 92vw); max-width: 92vw;"),
                            ):
                                ui.label("终止会话").classes("text-subtitle1 font-semibold")
                                ui.label(
                                    "终止后会话将标记为已终止（CANCELLED），"
                                    "默认保留 worktree 与已写代码。"
                                ).classes("text-body2 text-grey-7 q-mt-xs")
                                reason_in = (
                                    ui.input(
                                        label="终止原因（可选）",
                                        value="用户终止会话",
                                    )
                                    .props("outlined dense")
                                    .classes("w-full q-mt-sm")
                                )
                                cleanup_cb = None
                                if is_git and has_wt:
                                    cleanup_cb = ui.checkbox(
                                        "同时清理 worktree",
                                        value=False,
                                    ).classes("q-mt-xs")
                                with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
                                    ui.button("取消", on_click=cdlg.close).props("flat")

                                    async def _confirm_cancel() -> None:
                                        try:
                                            await self.service.cancel_session(
                                                tid,
                                                reason=(
                                                    str(reason_in.value or "").strip()
                                                    or "用户终止会话"
                                                ),
                                                cleanup_worktree=bool(
                                                    cleanup_cb.value if cleanup_cb else False
                                                ),
                                            )
                                            cdlg.close()
                                            ui.notify("会话已终止", type="info")
                                            await self.on_data_changed()
                                        except Exception as exc:
                                            ui.notify(f"终止会话失败: {exc}", type="negative")

                                    ui.button("确认终止", on_click=_confirm_cancel).props(
                                        "unelevated color=negative"
                                    )
                            cdlg.open()

                        ui.button(
                            "终止",
                            icon="stop_circle",
                            on_click=_open_cancel_dialog,
                        ).props("outline dense size=sm color=negative")

                    can_open_delivery = (
                        bool(session.worktree_path)
                        or bool(session.backup_dir)
                        or session.status == TaskStatus.DONE
                        or (
                            stage is not None
                            and stage.mode in {StageMode.GATE_VERIFY, StageMode.GIT_ACTION}
                        )
                    )
                    delivery_highlighted = session.status == TaskStatus.DONE or (
                        stage is not None
                        and stage.mode in {StageMode.GATE_VERIFY, StageMode.GIT_ACTION}
                    )

                    def _open_delivery_dialog() -> None:
                        with (
                            ui.dialog() as ddlg,
                            ui.card()
                            .style("width: min(820px, 94vw); max-width: 94vw; max-height: 86vh;")
                            .classes("flex flex-col no-wrap overflow-hidden q-pa-md gap-2"),
                        ):
                            with ui.row().classes("w-full items-center justify-between shrink-0"):
                                ui.label("交付与人工授权").classes("text-subtitle1 font-semibold")
                                ui.button(icon="close", on_click=ddlg.close).props(
                                    "flat round dense"
                                )
                            with ui.column().classes("w-full flex-1 min-h-0 overflow-y-auto"):
                                self._render_delivery_card(project, session, is_busy=is_busy)
                            with ui.row().classes("w-full justify-end shrink-0"):
                                ui.button("关闭", on_click=ddlg.close).props("flat size=sm")
                        ddlg.open()

                    delivery_btn = ui.button(
                        "交付",
                        icon="verified",
                        on_click=_open_delivery_dialog,
                    ).props(
                        "unelevated dense size=sm color=teal-8"
                        if delivery_highlighted
                        else "outline dense size=sm color=grey-8"
                    )
                    delivery_btn.set_enabled(can_open_delivery)
                    if not can_open_delivery:
                        delivery_btn.tooltip("产生工作区改动或进入验收阶段后可交付")
                    ui.button(
                        "刷新",
                        icon="refresh",
                        on_click=self.on_data_changed,
                    ).props("flat dense size=sm")
                    ui.button(
                        "工程细节",
                        icon="description",
                        on_click=self.on_toggle_details,
                    ).props("outline dense size=sm color=primary")

            # 第二行：左侧阶段进度条 + 右侧代理中文名 / 目标分支 / 会话设置（收拢为 2 行 Header）
            from autodeme.db.spec import DbAccessMode, DbEnvTier

            with ui.row().classes("w-full items-center justify-between gap-2 wrap q-mt-xs"):
                with ui.row().classes("items-center gap-1 wrap"):
                    for idx, st in enumerate(session.stages):
                        stage_art = session.artifacts.get(st.id)
                        is_stale = stage_art is not None and stage_art.status == "stale"
                        is_done_stage = (
                            session.status == TaskStatus.DONE or idx < session.current_stage_index
                        )
                        is_current = (
                            session.status != TaskStatus.DONE and idx == session.current_stage_index
                        )
                        is_error_here = is_current and session.status in {
                            TaskStatus.BLOCKED,
                            TaskStatus.FAILED,
                        }

                        if is_stale:
                            chip_color = "warning"
                            chip_icon = "update"
                            chip_label = f"{idx + 1}. {st.name} · 待重跑"
                            chip_text_color = "grey-9"
                        elif is_done_stage:
                            chip_color = "positive"
                            chip_icon = "check_circle"
                            chip_label = f"{idx + 1}. {st.name}"
                            chip_text_color = "white"
                        elif is_error_here:
                            chip_color = "negative"
                            chip_icon = "error"
                            chip_label = f"{idx + 1}. {st.name}"
                            chip_text_color = "white"
                        elif is_current:
                            chip_color = "primary"
                            chip_icon = "play_circle"
                            chip_label = f"{idx + 1}. {st.name}"
                            chip_text_color = "white"
                        else:
                            chip_color = "grey-5"
                            chip_icon = "radio_button_unchecked"
                            chip_label = f"{idx + 1}. {st.name}"
                            chip_text_color = "grey-9"

                        is_viewable = idx <= max_viewable_idx
                        is_selected_view = viewed_stage is not None and st.id == viewed_stage.id

                        async def _switch_stage_view(
                            target_st_id: str = st.id,
                            tid: str = session.task_id,
                            cur_st_id: str | None = stage.id if stage else None,
                        ) -> None:
                            if target_st_id == cur_st_id:
                                self.state.viewed_stage_by_task.pop(tid, None)
                            else:
                                self.state.viewed_stage_by_task[tid] = target_st_id
                            await self.refresh()

                        chip = ui.chip(
                            chip_label,
                            icon=chip_icon,
                            color=chip_color,
                            text_color=chip_text_color,
                            on_click=_switch_stage_view if is_viewable else None,
                        ).props("dense" + (" clickable" if is_viewable else ""))
                        if is_selected_view and is_viewing_history:
                            chip.classes("ring-2 ring-offset-1 ring-amber-500")
                        if is_viewable:
                            chip.tooltip(
                                "当前正在查看此阶段"
                                if is_selected_view
                                else f"点击查看「{st.name}」的对话与产物"
                            )
                        else:
                            chip.tooltip("尚未进入该阶段")
                        if idx < len(session.stages) - 1:
                            ui.icon("chevron_right", color="grey-5", size="16px")

                with ui.row().classes("items-center gap-2 wrap text-caption text-grey-8"):
                    if viewed_stage is not None:
                        agent_label = get_stage_agent_display_name(viewed_stage)
                        mode_label = STAGE_MODE_LABELS.get(
                            viewed_stage.mode, viewed_stage.mode.value
                        )
                        ui.label(f"{agent_label} · {mode_label}").classes("font-medium text-grey-9")
                    else:
                        ui.label("所有编排阶段已结束").classes("font-medium text-positive")

                async def _open_session_settings_dialog(
                    tid: str = session.task_id,
                    pid: str = project.project_id,
                    initial_tab: str = "branch",
                ) -> None:
                    cur_git_br: str | None = None
                    local_branches: list[str] = []
                    if project.is_git_repo:
                        try:
                            cur_git_br, local_branches = await self.service.get_project_branches(
                                pid
                            )
                        except Exception:
                            cur_git_br, local_branches = None, []

                    global_endpoints = getattr(self, "_global_endpoints", [])

                    with (
                        ui.dialog() as ssdlg,
                        ui.card()
                        .style("width: min(600px, 95vw); max-width: 95vw; max-height: 86vh;")
                        .classes("flex flex-col no-wrap overflow-hidden q-pa-md gap-2"),
                    ):
                        with ui.row().classes("w-full items-center justify-between shrink-0"):
                            ui.label("会话设置（仅对当前会话生效）").classes(
                                "text-subtitle1 font-semibold"
                            )
                            ui.button(icon="close", on_click=ssdlg.close).props("flat round dense")

                        with (
                            ui.tabs()
                            .props("dense align=left inline-label")
                            .classes("w-full shrink-0") as ss_tabs
                        ):
                            t_branch = ui.tab("branch", label="分支与隔离", icon="call_split")
                            t_model = ui.tab("model", label="端点与模型", icon="smart_toy")
                            t_refs = (
                                ui.tab("refs", label="参考仓库", icon="library_books")
                                if (project and project.reference_repos)
                                else None
                            )
                            t_db = (
                                ui.tab("db", label="数据库", icon="storage")
                                if (project and project.db_profiles)
                                else None
                            )
                            t_e2e = (
                                ui.tab("e2e", label="E2E 目标", icon="rocket_launch")
                                if (project and project.runtime_targets)
                                else None
                            )
                            t_safety = ui.tab("safety", label="安全边界", icon="security")

                        tab_val = initial_tab
                        valid_tabs = {"branch", "model", "safety"}
                        if t_refs is not None:
                            valid_tabs.add("refs")
                        if t_db is not None:
                            valid_tabs.add("db")
                        if t_e2e is not None:
                            valid_tabs.add("e2e")
                        if tab_val not in valid_tabs:
                            tab_val = "branch"

                        with ui.tab_panels(ss_tabs, value=tab_val).classes(
                            "w-full flex-1 min-h-0 overflow-y-auto"
                        ):
                            # 1. 分支与隔离
                            with ui.tab_panel(t_branch).classes("q-pa-sm gap-2"):
                                if not project.is_git_repo:
                                    iso_desc = (
                                        "隔离模式: 非 Git 路径锁 + 本地备份已就绪"
                                        if session.backup_dir
                                        else "隔离模式: 非 Git 路径分片锁（写前自动备份）"
                                    )
                                    ui.label(iso_desc).classes("text-body2 text-grey-8")
                                elif session.branch_locked:
                                    ui.label(
                                        f"当前会话已进入实施阶段，分支策略与目标分支已锁定："
                                        f"{session.target_branch or session.branch_name or '默认'}"
                                    ).classes("text-body2 text-grey-8")
                                else:
                                    default_local = (
                                        session.base_branch
                                        if session.base_branch
                                        and session.base_branch in local_branches
                                        else (
                                            cur_git_br
                                            if cur_git_br and cur_git_br in local_branches
                                            else (local_branches[0] if local_branches else None)
                                        )
                                    )
                                    draft_cfg: dict[str, str | None] = {
                                        "strategy": session.branch_strategy.value,
                                        "base_branch": default_local,
                                        "new_branch_name": (
                                            session.target_branch or ""
                                            if session.branch_strategy == BranchStrategy.NEW_BRANCH
                                            else ""
                                        ),
                                        "merge_target_branch": (
                                            session.target_branch
                                            if (
                                                session.branch_strategy
                                                == BranchStrategy.MERGE_INTO_EXISTING
                                                and session.target_branch in local_branches
                                            )
                                            else default_local
                                        ),
                                    }
                                    branch_opts = {b: b for b in local_branches}
                                    dynamic_fields = ui.column().classes("w-full gap-2 q-mt-xs")

                                    def _render_strategy_fields() -> None:
                                        dynamic_fields.clear()
                                        with dynamic_fields:
                                            if (
                                                draft_cfg["strategy"]
                                                == BranchStrategy.NEW_BRANCH.value
                                            ):
                                                if branch_opts:
                                                    bv = draft_cfg["base_branch"]
                                                    if bv not in branch_opts:
                                                        bv = next(iter(branch_opts))
                                                        draft_cfg["base_branch"] = bv
                                                    base_sel = (
                                                        ui.select(
                                                            options=branch_opts,
                                                            value=bv,
                                                            label="基线分支",
                                                        )
                                                        .props("outlined dense")
                                                        .classes("w-full")
                                                    )
                                                    base_sel.on_value_change(
                                                        lambda e: draft_cfg.__setitem__(
                                                            "base_branch",
                                                            str(e.value or "") or None,
                                                        )
                                                    )
                                                else:
                                                    base_in = (
                                                        ui.input(
                                                            label="基线分支",
                                                            value=draft_cfg["base_branch"] or "",
                                                            placeholder="例如 main",
                                                        )
                                                        .props("outlined dense")
                                                        .classes("w-full")
                                                    )
                                                    base_in.on_value_change(
                                                        lambda e: draft_cfg.__setitem__(
                                                            "base_branch",
                                                            str(e.value or "") or None,
                                                        )
                                                    )
                                                target_new_in = (
                                                    ui.input(
                                                        label="目标新分支名",
                                                        value=draft_cfg["new_branch_name"] or "",
                                                        placeholder="例如 feat/example-task",
                                                    )
                                                    .props("outlined dense")
                                                    .classes("w-full")
                                                )
                                                target_new_in.on_value_change(
                                                    lambda e: draft_cfg.__setitem__(
                                                        "new_branch_name", str(e.value or "")
                                                    )
                                                )
                                            else:
                                                if branch_opts:
                                                    mv = draft_cfg["merge_target_branch"]
                                                    if mv not in branch_opts:
                                                        mv = next(iter(branch_opts))
                                                        draft_cfg["merge_target_branch"] = mv
                                                    merge_sel = (
                                                        ui.select(
                                                            options=branch_opts,
                                                            value=mv,
                                                            label="目标既定分支",
                                                        )
                                                        .props("outlined dense")
                                                        .classes("w-full")
                                                    )
                                                    merge_sel.on_value_change(
                                                        lambda e: draft_cfg.__setitem__(
                                                            "merge_target_branch",
                                                            str(e.value or "") or None,
                                                        )
                                                    )
                                                else:
                                                    merge_in = (
                                                        ui.input(
                                                            label="目标既定分支",
                                                            value=(
                                                                draft_cfg["merge_target_branch"]
                                                                or ""
                                                            ),
                                                            placeholder="例如 main",
                                                        )
                                                        .props("outlined dense")
                                                        .classes("w-full")
                                                    )
                                                    merge_in.on_value_change(
                                                        lambda e: draft_cfg.__setitem__(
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
                                            value=str(draft_cfg["strategy"]),
                                            label="分支策略",
                                            on_change=lambda e: (
                                                draft_cfg.__setitem__(
                                                    "strategy",
                                                    str(e.value or BranchStrategy.NEW_BRANCH.value),
                                                ),
                                                _render_strategy_fields(),
                                            ),
                                        )
                                        .props("outlined dense")
                                        .classes("w-full")
                                    )
                                    _render_strategy_fields()

                                    async def _save_branch() -> None:
                                        chosen_st = BranchStrategy(str(strat_sel.value))
                                        if chosen_st == BranchStrategy.NEW_BRANCH:
                                            cb = (draft_cfg["base_branch"] or "").strip() or (
                                                cur_git_br or None
                                            )
                                            ct = (
                                                draft_cfg["new_branch_name"] or ""
                                            ).strip() or None
                                        else:
                                            cb = None
                                            ct = (
                                                draft_cfg["merge_target_branch"] or ""
                                            ).strip() or None
                                        try:
                                            await self.service.update_session_branch_config(
                                                tid,
                                                branch_strategy=chosen_st,
                                                target_branch=ct,
                                                base_branch=cb,
                                            )
                                            ssdlg.close()
                                            await self.on_data_changed()
                                            ui.notify("已更新分支配置", type="positive")
                                        except Exception as exc:
                                            ui.notify(f"更新分支配置失败: {exc}", type="negative")

                                    with ui.row().classes("w-full justify-end q-mt-sm"):
                                        ui.button("保存分支配置", on_click=_save_branch).props(
                                            "unelevated color=primary size=sm"
                                        )

                            # 2. 端点与模型
                            with ui.tab_panel(t_model).classes("q-pa-sm gap-3"):
                                ep_sel: ui.select | None = None
                                if global_endpoints:
                                    opts = {"__inherit__": "继承项目 / 全局默认"}
                                    for e in global_endpoints:
                                        opts[e.endpoint_id] = f"{e.name} ({e.internet_env})"
                                    ep_sel = (
                                        ui.select(
                                            options=opts,
                                            value=(
                                                session.endpoint_id
                                                if session.endpoint_id in opts
                                                else "__inherit__"
                                            ),
                                            label="SDK 端点",
                                        )
                                        .props("dense outlined")
                                        .classes("w-full")
                                    )
                                status_lbl = ui.label("点击「刷新模型列表」读取可用模型").classes(
                                    "text-caption text-grey-7"
                                )
                                cur_override = session.model_override
                                m_opts: dict[str, str] = {
                                    "__inherit__": "恢复继承（端点默认 / 预设）"
                                }
                                if cur_override:
                                    m_opts[cur_override] = f"{cur_override}（当前）"
                                model_sel = (
                                    ui.select(
                                        options=m_opts,
                                        value=cur_override or "__inherit__",
                                        label="会话模型（仅支持下拉选择，阶段显式模型优先）",
                                    )
                                    .props("dense outlined")
                                    .classes("w-full")
                                )

                                async def _load_models(force: bool = False) -> None:
                                    status_lbl.text = (
                                        "正在刷新可用模型列表..."
                                        if force
                                        else "正在读取可用模型列表（10 分钟缓存）..."
                                    )
                                    res = await self.service.list_available_models(
                                        task_id=tid, force_refresh=force
                                    )
                                    next_opts = {"__inherit__": "恢复继承（端点默认 / 预设）"}
                                    for m in res.models:
                                        desc = f" — {m.description}" if m.description else ""
                                        next_opts[m.model_id] = f"{m.name} ({m.model_id}){desc}"
                                    if cur_override and cur_override not in next_opts:
                                        next_opts[cur_override] = f"{cur_override}（当前自定义）"
                                    model_sel.options = next_opts
                                    model_sel.value = (
                                        cur_override if cur_override in next_opts else "__inherit__"
                                    )
                                    model_sel.update()
                                    src_map = {
                                        "live": "实时拉取",
                                        "cache": "命中缓存",
                                        "fallback": "降级",
                                    }
                                    err_txt = f" · {res.error}" if res.error else ""
                                    status_lbl.text = (
                                        f"来源: {src_map.get(res.source, res.source)} · "
                                        f"共 {len(res.models)} 个模型{err_txt}"
                                    )

                                async def _save_ep_and_model() -> None:
                                    try:
                                        if ep_sel is not None:
                                            raw_e = str(ep_sel.value or "__inherit__")
                                            await self.service.update_session_endpoint(
                                                tid,
                                                None if raw_e == "__inherit__" else raw_e,
                                            )
                                        picked = str(model_sel.value or "__inherit__")
                                        target_m = None if picked == "__inherit__" else picked
                                        await self.service.update_session_model(tid, target_m)
                                        ssdlg.close()
                                        await self.on_data_changed()
                                        ui.notify("已更新会话端点与模型", type="positive")
                                    except Exception as exc:
                                        ui.notify(f"更新失败: {exc}", type="negative")

                                with ui.row().classes(
                                    "w-full justify-between items-center q-mt-xs"
                                ):
                                    ui.button(
                                        "刷新模型列表",
                                        icon="refresh",
                                        on_click=lambda: ui.timer(
                                            0.01, lambda: _load_models(force=True), once=True
                                        ),
                                    ).props("flat dense color=primary size=sm")
                                    ui.button("应用到本会话", on_click=_save_ep_and_model).props(
                                        "unelevated color=primary size=sm"
                                    )

                            # 3. 参考仓库
                            if t_refs is not None and project:
                                with ui.tab_panel(t_refs).classes("q-pa-sm gap-2"):
                                    cur_set = set(session.mounted_ref_repo_ids)
                                    checks: dict[str, ui.checkbox] = {}
                                    ui.label(
                                        "勾选需要在本会话中只读挂载的参考仓库，不会修改项目配置。"
                                    ).classes("text-caption text-grey-7")
                                    for ref in project.reference_repos:
                                        with ui.row().classes("w-full items-center gap-2 no-wrap"):
                                            chk = ui.checkbox(value=ref.id in cur_set).props(
                                                "dense"
                                            )
                                            checks[ref.id] = chk
                                            ui.badge(ref.alias, color="cyan-8")
                                            if ref.enable_lsp:
                                                ui.badge("只读 LSP", color="indigo-7").props(
                                                    "outline"
                                                )
                                            if ref.purpose:
                                                ui.label(ref.purpose).classes(
                                                    "text-caption text-grey-7 truncate flex-1"
                                                )

                                    async def _save_refs() -> None:
                                        selected_ids = [rid for rid, c in checks.items() if c.value]
                                        try:
                                            await self.service.update_session_reference_repos(
                                                tid, selected_ids
                                            )
                                            ssdlg.close()
                                            await self.on_data_changed()
                                            ui.notify("已更新当前会话挂载参考仓库", type="positive")
                                        except Exception as exc:
                                            ui.notify(f"更新参考仓库失败: {exc}", type="negative")

                                    with ui.row().classes("w-full justify-end q-mt-sm"):
                                        ui.button("应用到本会话", on_click=_save_refs).props(
                                            "unelevated color=primary size=sm"
                                        )

                            # 4. 数据库环境
                            if t_db is not None and project:
                                with ui.tab_panel(t_db).classes("q-pa-sm gap-2"):
                                    selectable = [
                                        p
                                        for p in project.db_profiles
                                        if p.env_tier != DbEnvTier.PROD_BLOCKED
                                    ]
                                    ui.label(
                                        "切换或提权至 readonly_rows 不会反向修改项目默认配置。"
                                    ).classes("text-caption text-grey-7")
                                    prof_opts = {"__none__": "不连接数据库"}
                                    for p in selectable:
                                        prof_opts[p.profile_id] = f"{p.label} ({p.env_tier.value})"
                                    prof_sel = (
                                        ui.select(
                                            options=prof_opts,
                                            value=(
                                                session.db_profile_id
                                                if session.db_profile_id in prof_opts
                                                else "__none__"
                                            ),
                                            label="数据库环境",
                                        )
                                        .props("dense outlined")
                                        .classes("w-full")
                                    )
                                    mode_sel = (
                                        ui.select(
                                            options={
                                                DbAccessMode.NONE.value: "关闭 (none)",
                                                DbAccessMode.SCHEMA_ONLY.value: (
                                                    "仅表结构 (schema_only)"
                                                ),
                                                DbAccessMode.READONLY_ROWS.value: (
                                                    "受限只读查询 (readonly_rows)"
                                                ),
                                            },
                                            value=session.db_access_mode.value,
                                            label="会话数据粒度",
                                        )
                                        .props("dense outlined")
                                        .classes("w-full")
                                    )

                                    async def _save_db() -> None:
                                        raw_pid = str(prof_sel.value or "__none__")
                                        raw_mode = DbAccessMode(str(mode_sel.value or "none"))
                                        target_pid = None if raw_pid == "__none__" else raw_pid
                                        if target_pid is None:
                                            raw_mode = DbAccessMode.NONE
                                        elif raw_mode == DbAccessMode.NONE:
                                            raw_mode = DbAccessMode.SCHEMA_ONLY
                                        try:
                                            await self.service.update_session_db_binding(
                                                tid,
                                                profile_id=target_pid,
                                                access_mode=raw_mode,
                                            )
                                            ssdlg.close()
                                            await self.on_data_changed()
                                            ui.notify("已更新当前会话 DB 环境", type="positive")
                                        except Exception as exc:
                                            ui.notify(f"更新 DB 环境失败: {exc}", type="negative")

                                    with ui.row().classes("w-full justify-end q-mt-sm"):
                                        ui.button("应用到本会话", on_click=_save_db).props(
                                            "unelevated color=primary size=sm"
                                        )

                            # 5. E2E 目标
                            if t_e2e is not None and project:
                                with ui.tab_panel(t_e2e).classes("q-pa-sm gap-2"):
                                    t_opts = {"__none__": "不启用 E2E 目标"}
                                    for t in project.runtime_targets:
                                        t_opts[t.id] = f"{t.name} ({t.mode.value})"
                                    t_sel = (
                                        ui.select(
                                            options=t_opts,
                                            value=(
                                                session.e2e_target_id
                                                if session.e2e_target_id in t_opts
                                                else "__none__"
                                            ),
                                            label="运行目标",
                                        )
                                        .props("dense outlined")
                                        .classes("w-full")
                                    )
                                    a_opts = {"__none__": "不绑定认证 Profile"}
                                    for a in project.auth_profiles:
                                        a_opts[a.profile_id] = f"{a.label} ({a.mode})"
                                    a_sel = (
                                        ui.select(
                                            options=a_opts,
                                            value=(
                                                session.e2e_auth_profile_id
                                                if session.e2e_auth_profile_id in a_opts
                                                else "__none__"
                                            ),
                                            label="认证 Profile（仅存引用）",
                                        )
                                        .props("dense outlined")
                                        .classes("w-full")
                                    )

                                    async def _save_e2e() -> None:
                                        rt = str(t_sel.value or "__none__")
                                        ra = str(a_sel.value or "__none__")
                                        try:
                                            await self.service.update_session_e2e_binding(
                                                tid,
                                                target_id=None if rt == "__none__" else rt,
                                                auth_profile_id=None if ra == "__none__" else ra,
                                            )
                                            ssdlg.close()
                                            await self.on_data_changed()
                                            ui.notify("已更新当前会话 E2E 目标", type="positive")
                                        except Exception as exc:
                                            ui.notify(f"更新 E2E 目标失败: {exc}", type="negative")

                                    with ui.row().classes("w-full justify-end q-mt-sm"):
                                        ui.button("应用到本会话", on_click=_save_e2e).props(
                                            "unelevated color=primary size=sm"
                                        )

                            # 6. 安全边界（只读说明）
                            with ui.tab_panel(t_safety).classes("q-pa-sm gap-2"):
                                ui.label(f"安全边界：{SAFETY_BOUNDARY_SUMMARY}").classes(
                                    "text-body2 text-grey-9"
                                )
                                iso_lbl = (
                                    "Git Worktree 并行隔离（进入写阶段自动创建独立工作树）"
                                    if project.is_git_repo
                                    else (
                                        "非 Git 路径锁 + 本地写前备份"
                                        if session.backup_dir
                                        else "非 Git 路径分片锁（写前自动备份）"
                                    )
                                )
                                ui.label(f"隔离模式：{iso_lbl}").classes("text-body2 text-grey-8")

                        with ui.row().classes("w-full justify-end shrink-0"):
                            ui.button("关闭", on_click=ssdlg.close).props("flat size=sm")

                    ssdlg.open()

                # 右侧轻量状态 + 统一「会话设置」按钮
                with ui.row().classes("items-center gap-2 wrap"):
                    if project.is_git_repo:
                        display_target = session.target_branch or session.branch_name
                        lock_suffix = " 🔒" if session.branch_locked else ""
                        if session.branch_strategy == BranchStrategy.MERGE_INTO_EXISTING:
                            br_text = f"🔀 {display_target or '目标分支'}{lock_suffix}"
                        elif display_target:
                            br_text = f"🌱 {display_target}{lock_suffix}"
                        else:
                            br_text = None
                        if br_text:
                            br_badge = ui.badge(br_text, color="teal-7").props("outline")
                            if not session.branch_locked:
                                br_badge.classes("cursor-pointer").on(
                                    "click",
                                    lambda: _open_session_settings_dialog(initial_tab="branch"),
                                )

                    if session.db_access_mode == DbAccessMode.READONLY_ROWS:
                        ui.badge("DB 只读查询", color="deep-orange-7").props("outline").classes(
                            "cursor-pointer"
                        ).on(
                            "click",
                            lambda: _open_session_settings_dialog(initial_tab="db"),
                        )

                    ui.button(
                        "会话设置",
                        icon="tune",
                        on_click=lambda: _open_session_settings_dialog(initial_tab="branch"),
                    ).props("outline dense size=sm color=grey-8")

            # 失败/阻断提示条（公理 9：失败不静默）
            if session.error_message or session.status == TaskStatus.BLOCKED:
                with ui.row().classes(
                    "w-full items-center gap-2 q-mt-sm q-pa-sm bg-red-1 text-negative rounded wrap"
                ):
                    ui.icon("warning", size="20px")
                    ui.label(
                        session.error_message or "当前阶段执行受阻，请排查或一键回修并重验。"
                    ).classes("text-body2 flex-1")
                    if session.status == TaskStatus.BLOCKED:

                        async def _on_repair_verify(tid: str = session.task_id) -> None:
                            if not hasattr(self.service, "repair_failed_verify"):
                                ui.notify("当前服务版本暂不支持一键回修并重验", type="warning")
                                return
                            self.state.busy_task_ids.add(tid)
                            await self.refresh()
                            try:
                                updated = await self.service.repair_failed_verify(tid)
                                if updated.status in {
                                    TaskStatus.BLOCKED,
                                    TaskStatus.FAILED,
                                    TaskStatus.WAITING_INPUT,
                                }:
                                    reason = updated.error_message or updated.status.value
                                    ui.notify(f"回修并重验未通过: {reason}", type="warning")
                                else:
                                    ui.notify("已完成回修并重验", type="positive")
                            except Exception as exc:
                                ui.notify(f"回修并重验失败: {exc}", type="negative")
                            finally:
                                self.state.busy_task_ids.discard(tid)
                                await self.on_data_changed()

                        ui.button(
                            "一键回修并重验",
                            icon="healing",
                            color="warning",
                            on_click=_on_repair_verify,
                        ).props("unelevated dense size=sm").set_enabled(not is_busy)

        # 1.2 历史阶段只读回看提示条（仅查看非当前阶段时显示）
        if is_viewing_history and viewed_stage is not None:
            with ui.row().classes(
                "w-full items-center justify-between gap-2 q-pa-sm q-px-md "
                "bg-amber-1 border border-amber-4 rounded wrap"
            ):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("history", color="amber-9", size="20px")
                    hist_label = (
                        f"正在查看历史阶段「{viewed_stage.name}」· 已完成（只读）"
                        if session.status == TaskStatus.DONE
                        else f"正在回看历史阶段「{viewed_stage.name}」· 已冻结（只读）"
                    )
                    ui.label(hist_label).classes("text-body2 font-medium text-grey-9")
                with ui.row().classes("items-center gap-2"):
                    if session.status != TaskStatus.CANCELLED:
                        ui.button(
                            "回退至此阶段重做",
                            icon="history",
                            on_click=lambda target_id=viewed_stage.id: _open_rewind_dialog(
                                target_id
                            ),
                        ).props("outline dense size=sm color=orange-9").set_enabled(not is_busy)
                    if session.status != TaskStatus.DONE and stage is not None:

                        async def _back_to_current(tid: str = session.task_id) -> None:
                            self.state.viewed_stage_by_task.pop(tid, None)
                            await self.refresh()

                        ui.button(
                            "回到当前阶段",
                            icon="arrow_forward",
                            on_click=_back_to_current,
                        ).props("unelevated dense size=sm color=primary")

        # 1.5 实时执行轨迹（仅运行态且在当前阶段显示）
        if not is_viewing_history and session.status in {
            TaskStatus.IMPLEMENTING,
            TaskStatus.VERIFYING,
        }:
            self._render_live_progress_card(session)

        # 2. 对话流区域（按当前查看阶段过滤）
        stage_messages = (
            [m for m in session.messages if m.stage_id == viewed_stage.id]
            if viewed_stage is not None
            else list(session.messages)
        )
        with ui.card().props("flat bordered").classes("w-full q-pa-md"):
            conv_title = (
                f"阶段对话流 · {viewed_stage.name}" if viewed_stage is not None else "阶段对话流"
            )
            ui.label(conv_title).classes("text-subtitle2 font-semibold q-mb-sm")
            with ui.column().classes("w-full gap-2 q-pr-xs"):
                if not stage_messages:
                    if not session.messages and session.plan.requirement.strip():
                        with ui.card().props("flat").classes("w-full bg-blue-1 q-pa-sm rounded"):
                            ui.label("初始需求").classes("text-caption font-semibold text-primary")
                            ui.markdown(session.plan.requirement).classes("text-body2")
                        ui.label(
                            "当前尚无对话记录。可在底部输入框与当前阶段只读代理对齐需求与方案，或直接点击下方按钮冻结推进。"
                        ).classes("text-caption text-grey-7")
                    elif is_viewing_history:
                        ui.label("该阶段暂无对话记录。").classes("text-body2 text-grey-7 q-py-sm")
                    else:
                        ui.label(
                            "新会话已就绪！请在下方直接输入你的开发需求开始对齐；发送首条消息后后台将自动生成会话标题。"
                        ).classes("text-body2 text-grey-7 q-py-sm")
                else:
                    stage_name_map = {st.id: st.name for st in session.stages}
                    for msg in stage_messages:
                        is_user = msg.role == "user"
                        stage_label = stage_name_map.get(msg.stage_id, msg.stage_id)
                        sender_name = "我" if is_user else f"代理 · {stage_label}"
                        with (
                            ui.chat_message(
                                name=sender_name,
                                stamp=msg.created_at.strftime("%H:%M:%S"),
                                sent=is_user,
                            )
                            .props(
                                "bg-color=blue-1 text-color=dark"
                                if is_user
                                else "bg-color=grey-2 text-color=dark"
                            )
                            .classes("w-full")
                        ):
                            ui.markdown(msg.content)

        # 3. 内嵌阶段产物确认卡（按当前查看阶段展示；阶段级操作就近挂载）
        can_patch_here = session.status != TaskStatus.CANCELLED and (
            session.status in {TaskStatus.BLOCKED, TaskStatus.PAUSED}
            or (
                stage is not None
                and stage.mode
                in {
                    StageMode.AUTONOMOUS_WRITE,
                    StageMode.GATE_VERIFY,
                    StageMode.GIT_ACTION,
                }
            )
        )
        can_reset_here = (
            not is_viewing_history and stage is not None and session.status != TaskStatus.CANCELLED
        )
        self._render_artifact_card(
            project,
            session,
            is_busy=is_busy,
            viewed_stage=viewed_stage,
            is_viewing_history=is_viewing_history,
            on_patch=_open_patch_dialog if (not is_viewing_history and can_patch_here) else None,
            on_reset_stage=_open_reset_stage_dialog if can_reset_here else None,
        )

        # 4. 交付与人工授权已收拢至 Header 右侧「交付」按钮弹窗

        # 5. 底部固定对话输入框（仅当前阶段为只读对话对齐且未回看历史时可用）
        if (
            not is_viewing_history
            and stage is not None
            and stage.mode == StageMode.INTERACTIVE_READONLY
            and session.status != TaskStatus.DONE
        ):
            self._render_chat_input_bar(project, session, is_busy=is_busy)

    def _render_artifact_card(
        self,
        project: ProjectConfig,
        session: TaskRecord,
        *,
        is_busy: bool,
        viewed_stage=None,
        is_viewing_history: bool = False,
        on_patch: Callable[[], None] | None = None,
        on_reset_stage: Callable[[], None] | None = None,
    ) -> None:
        target_stage = viewed_stage if viewed_stage is not None else session.current_stage
        stage = None if is_viewing_history else session.current_stage
        latest_artifact = None
        if target_stage is not None and target_stage.id in session.artifacts:
            latest_artifact = session.artifacts[target_stage.id]
        elif not is_viewing_history and session.artifacts:
            latest_artifact = list(session.artifacts.values())[-1]

        with ui.card().props("flat bordered").classes("w-full q-pa-md bg-grey-1"):
            with ui.row().classes("w-full items-center justify-between gap-2 wrap"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("fact_check", color="primary")
                    title_text = (
                        f"阶段产物确认卡 · {latest_artifact.title}"
                        if latest_artifact
                        else (
                            f"阶段产物 · {target_stage.name}"
                            if target_stage is not None
                            else "阶段方案确认卡（Plan IR）"
                        )
                    )
                    ui.label(title_text).classes("text-subtitle2 font-semibold")
                    if latest_artifact and latest_artifact.frozen:
                        ui.badge("已冻结", color="indigo-7")
                    elif not is_viewing_history and session.snapshot is not None:
                        ui.badge("快照已冻结", color="indigo-7")
                    elif not is_viewing_history:
                        ui.badge("草稿态", color="amber-8")

                with ui.row().classes("items-center gap-2 wrap"):
                    plan_json_str = json.dumps(
                        session.plan.model_dump(), ensure_ascii=False, indent=2
                    )
                    ui.button(
                        "JSON",
                        icon="data_object",
                        on_click=lambda s=plan_json_str: _open_code_dialog(
                            "Plan IR JSON", s, language="json"
                        ),
                    ).props("flat dense size=sm color=grey-7").tooltip("查看完整 Plan IR JSON")
                    if on_patch is not None:
                        ui.button(
                            "小修微调",
                            icon="build",
                            on_click=on_patch,
                        ).props("outline dense size=sm color=deep-purple-6").set_enabled(
                            not is_busy
                        )
                    if on_reset_stage is not None:
                        ui.button(
                            "重置本阶段",
                            icon="restart_alt",
                            on_click=on_reset_stage,
                        ).props("outline dense size=sm color=deep-orange-7").set_enabled(
                            not is_busy
                        )

                    if latest_artifact is not None and latest_artifact.stage_id in {"req", "plan"}:
                        kc_stage_id = latest_artifact.stage_id
                        kc_stage_label = next(
                            (s.name for s in session.stages if s.id == kc_stage_id),
                            kc_stage_id,
                        )

                        def _open_promote_kc_dialog(
                            tid: str = session.task_id,
                            st_id: str = kc_stage_id,
                            default_title: str = f"{session.title} · {kc_stage_label}",
                        ) -> None:
                            with (
                                ui.dialog() as kcdlg,
                                ui.card().style("width: min(500px, 92vw); max-width: 92vw;"),
                            ):
                                ui.label("沉淀为参考知识卡片").classes(
                                    "text-subtitle1 font-semibold"
                                )
                                ui.label(
                                    "仅保存到本地账本目录，不会修改目标 Git 仓库；"
                                    "后续会话按索引按需读取。"
                                ).classes("text-caption text-grey-7 q-mt-xs")
                                kc_title_in = (
                                    ui.input(label="卡片标题", value=default_title)
                                    .props("outlined dense autofocus")
                                    .classes("w-full q-mt-sm")
                                )
                                kc_globs_in = (
                                    ui.input(
                                        label="关联路径/globs（可选，逗号分隔）",
                                        placeholder=(
                                            "backend/services/order/, frontend/src/views/"
                                        ),
                                    )
                                    .props("outlined dense")
                                    .classes("w-full q-mt-xs")
                                )
                                with ui.row().classes("w-full justify-end gap-2 q-mt-md"):
                                    ui.button("取消", on_click=kcdlg.close).props("flat")

                                    async def _save_kc() -> None:
                                        title_val = str(kc_title_in.value or "").strip()
                                        if not title_val:
                                            ui.notify("卡片标题不能为空", type="warning")
                                            return
                                        raw_globs = str(kc_globs_in.value or "")
                                        globs_list = [
                                            g.strip() for g in raw_globs.split(",") if g.strip()
                                        ]
                                        try:
                                            card = await (
                                                self.service.promote_artifact_to_knowledge_card(
                                                    tid,
                                                    st_id,
                                                    title=title_val,
                                                    globs=globs_list,
                                                )
                                            )
                                            kcdlg.close()
                                            ui.notify(
                                                f"已沉淀参考知识卡片：{card.title}",
                                                type="positive",
                                            )
                                        except Exception as exc:
                                            ui.notify(f"沉淀失败: {exc}", type="negative")

                                    ui.button("保存卡片", on_click=_save_kc).props(
                                        "unelevated color=indigo"
                                    )
                            kcdlg.open()

                        ui.button(
                            "沉淀为参考知识",
                            icon="bookmark_add",
                            on_click=_open_promote_kc_dialog,
                        ).props("flat dense color=indigo")

            summary_text = (
                latest_artifact.summary
                if latest_artifact and latest_artifact.summary
                else (
                    "（该阶段尚未生成产物记录）"
                    if is_viewing_history
                    else (
                        session.plan.summary
                        or session.plan.requirement
                        or "（尚未输入需求，请在下方对话区开始对齐）"
                    )
                )
            )
            ui.markdown(summary_text).classes("text-body2 q-mt-xs")

            with ui.row().classes("w-full gap-4 wrap text-caption text-grey-8 q-mt-xs"):
                focus_display = list(session.plan.focus_paths)
                if (
                    session.plan.reference_module
                    and session.plan.reference_module not in focus_display
                ):
                    focus_display.insert(0, session.plan.reference_module)
                if focus_display:
                    ui.label(f"关联模块/文件: {', '.join(focus_display)}").classes("font-mono")
                if session.plan.target_files:
                    ui.label(f"限定写入目标: {', '.join(session.plan.target_files)}").classes(
                        "font-mono"
                    )
                else:
                    ui.label(f"后台安全边界: {SAFETY_BOUNDARY_SUMMARY}").classes("text-indigo-9")

            # 可编辑写入范围与验收命令（由 Stage 2 architect 自动回填，用户确认/补充后冻结）
            target_scope_in = None
            forbid_scope_in = None
            accept_cmds_in = None
            if (
                stage is not None
                and stage.mode == StageMode.INTERACTIVE_READONLY
                and session.snapshot is None
                and session.status != TaskStatus.DONE
            ):
                with (
                    ui.expansion(
                        "编辑写入范围与验收命令（冻结前生效，支持目录前缀）",
                        icon="tune",
                        value=bool(session.plan.target_files or session.plan.acceptance_commands),
                    )
                    .props("dense")
                    .classes("w-full q-mt-xs border rounded bg-white")
                ):
                    with ui.column().classes("w-full q-pa-sm gap-2"):
                        target_scope_in = (
                            ui.textarea(
                                label="允许写入范围（每行一条：精确文件或模块目录前缀，留空=整仓）",
                                value="\n".join(session.plan.target_files),
                            )
                            .props("dense outlined autogrow rows=2")
                            .classes("w-full font-mono text-caption")
                        )
                        forbid_scope_in = (
                            ui.textarea(
                                label="禁改路径（每行一条，可选）",
                                value="\n".join(session.plan.forbidden_paths),
                            )
                            .props("dense outlined autogrow rows=1")
                            .classes("w-full font-mono text-caption")
                        )
                        accept_cmds_in = (
                            ui.textarea(
                                label=(
                                    "验收命令（每行一条，支持 {CHANGED_MODULES} / {CHANGED_FILES}）"
                                ),
                                value="\n".join(session.plan.acceptance_commands),
                            )
                            .props("dense outlined autogrow rows=1")
                            .classes("w-full font-mono text-caption")
                        )

            # JSON 已收敛至右上角「JSON」弹窗按钮

            # 操作按钮区
            if stage is not None and session.status != TaskStatus.DONE:
                with ui.row().classes("w-full items-center gap-2 q-mt-sm wrap"):
                    if stage.mode != StageMode.GIT_ACTION:

                        async def _on_freeze_and_advance() -> None:
                            tid = session.task_id
                            plan_override = None
                            if target_scope_in is not None:
                                parsed_targets = [
                                    ln.strip()
                                    for ln in str(target_scope_in.value or "").splitlines()
                                    if ln.strip()
                                ]
                                parsed_forbid = [
                                    ln.strip()
                                    for ln in str(
                                        forbid_scope_in.value if forbid_scope_in else ""
                                    ).splitlines()
                                    if ln.strip()
                                ]
                                parsed_accept = [
                                    ln.strip()
                                    for ln in str(
                                        accept_cmds_in.value if accept_cmds_in else ""
                                    ).splitlines()
                                    if ln.strip()
                                ]
                                plan_override = session.plan.model_copy(
                                    update={
                                        "target_files": parsed_targets,
                                        "forbidden_paths": parsed_forbid,
                                        "acceptance_commands": parsed_accept,
                                    }
                                )
                            self.state.busy_task_ids.add(tid)
                            await self.refresh()

                            async def _runner_job() -> None:
                                try:
                                    updated = await self.service.freeze_and_advance(
                                        tid, plan_override=plan_override
                                    )
                                    if updated.status in {TaskStatus.BLOCKED, TaskStatus.FAILED}:
                                        reason = updated.error_message or updated.status.value
                                        ui.notify(f"阶段推进受阻: {reason}", type="warning")
                                    else:
                                        ui.notify("阶段已确认并推进完成", type="positive")
                                except Exception as exc:
                                    ui.notify(f"推进阶段失败: {exc}", type="negative")
                                finally:
                                    self.state.busy_task_ids.discard(tid)
                                    await self.on_data_changed()

                            bg_task = asyncio.create_task(_runner_job())
                            self.service.register_running_task(tid, bg_task)
                            self._background_tasks.add(bg_task)
                            bg_task.add_done_callback(self._background_tasks.discard)

                        ui.button(
                            "✔ 确认并冻结 → 进入下一阶段",
                            on_click=_on_freeze_and_advance,
                        ).props("unelevated color=primary").set_enabled(not is_busy)

                    if stage.allow_skip:

                        async def _on_skip() -> None:
                            try:
                                await self.service.skip_current_stage(session.task_id)
                                ui.notify(f"已跳过阶段：{stage.name}", type="info")
                                await self.on_data_changed()
                            except Exception as exc:
                                ui.notify(f"跳过阶段失败: {exc}", type="negative")

                        ui.button("跳过此阶段", icon="skip_next", on_click=_on_skip).props(
                            "outline color=grey-8"
                        ).set_enabled(not is_busy)

    def _render_delivery_card(
        self,
        project: ProjectConfig,
        session: TaskRecord,
        *,
        is_busy: bool,
    ) -> None:
        with ui.card().props("flat bordered").classes("w-full q-pa-md"):
            with ui.row().classes("w-full items-center justify-end gap-2 wrap"):

                async def _on_view_diff() -> None:
                    await _open_multi_file_diff_dialog(self.service, session)

                ui.button("查看改动 Diff", icon="difference", on_click=_on_view_diff).props(
                    "outline color=primary size=sm"
                )

            if project.is_git_repo:
                # Git 项目：支持仅本地提交 / 提交并推送远端，严禁强推
                ui.label(
                    "提交前将自动执行安全扫描、fetch → rebase → 冲突处理 → 重跑验收，严禁强推。"
                ).classes("text-caption text-grey-7 q-mt-xs")
                if session.status == TaskStatus.WAITING_INPUT and session.error_message:
                    with ui.row().classes(
                        "w-full items-center gap-2 q-mt-xs q-pa-sm "
                        "bg-orange-1 text-orange-10 rounded"
                    ):
                        ui.icon("gpp_maybe", size="20px")
                        ui.label(f"交付待处理：{session.error_message}").classes(
                            "text-body2 flex-1"
                        )
                from autodeme.assets.git_conventions import (
                    build_commit_body_draft,
                    render_commit_message,
                )

                conventions = project.git_conventions
                allowed_types = list(conventions.allowed_types or ["feat", "fix", "refactor"])
                init_type = (
                    session.commit_type
                    if session.commit_type in allowed_types
                    else allowed_types[0]
                )
                init_subject = session.commit_subject or session.title
                init_body = session.commit_body
                if not init_body.strip():
                    # 纯确定性预填：摘要 + 涉及文件（≥6 按目录聚合） + 闸门结果
                    latest_art = list(session.artifacts.values())[-1] if session.artifacts else None
                    prefill_summary = (
                        latest_art.summary
                        if latest_art and latest_art.summary
                        else (session.plan.summary or session.plan.requirement)
                    )
                    prefill_files = list(session.plan.target_files)
                    gate_status = ""
                    for r in reversed(session.receipts):
                        if r.gate_results:
                            passed = sum(1 for g in r.gate_results if g.passed)
                            total = len(r.gate_results)
                            gate_status = (
                                f"闸门全部通过（{passed}/{total}）"
                                if passed == total
                                else f"闸门未全通过（{passed}/{total}）"
                            )
                            break
                    init_body = build_commit_body_draft(
                        summary=prefill_summary,
                        files=prefill_files,
                        gate_status=gate_status,
                    )

                with ui.column().classes("w-full gap-2 q-mt-xs"):
                    with ui.row().classes("w-full items-center gap-2 wrap"):
                        type_sel = (
                            ui.select(
                                options={t: t for t in allowed_types},
                                value=init_type,
                                label="类型 (type) *",
                            )
                            .props("dense outlined")
                            .classes("w-36")
                        )
                        scope_in = (
                            ui.input(
                                label="范围 (scope，可选)",
                                value=session.commit_scope,
                                placeholder="例如 auth",
                            )
                            .props("dense outlined clearable")
                            .classes("flex-1 min-w-[140px]")
                        )
                        ticket_in = (
                            ui.input(
                                label="关联单号 (ticket，可选)",
                                value=session.commit_ticket,
                                placeholder="例如 PROJ-128",
                            )
                            .props("dense outlined clearable")
                            .classes("flex-1 min-w-[140px]")
                        )

                    subject_in = (
                        ui.input(
                            label="简短标题 (subject) *",
                            value=init_subject,
                            placeholder="描述本次改动的核心目的",
                        )
                        .props("dense outlined")
                        .classes("w-full")
                    )
                    body_in = (
                        ui.textarea(
                            label="详细说明 (body，可选，已自动预填摘要)",
                            value=init_body,
                            placeholder="可留空生成单行提交，或补充改动要点",
                        )
                        .props("dense outlined autogrow rows=4")
                        .classes("w-full font-mono")
                    )

                    ui.label("Commit Message 实时预览").classes(
                        "text-caption font-medium text-grey-8 q-mt-xs"
                    )
                    preview_code = ui.code("", language="text").classes(
                        "w-full autodeme-code-wrap max-h-40 overflow-auto"
                    )

                    def _render_preview() -> str:
                        rendered = render_commit_message(
                            conventions.commit_template,
                            change_type=str(type_sel.value or init_type),
                            scope=str(scope_in.value or ""),
                            subject=str(subject_in.value or ""),
                            ticket=str(ticket_in.value or ""),
                            body=str(body_in.value or ""),
                        )
                        preview_code.content = rendered
                        return rendered

                    _render_preview()
                    type_sel.on_value_change(lambda _e: _render_preview())
                    scope_in.on_value_change(lambda _e: _render_preview())
                    ticket_in.on_value_change(lambda _e: _render_preview())
                    subject_in.on_value_change(lambda _e: _render_preview())
                    body_in.on_value_change(lambda _e: _render_preview())

                    async def _on_authorize_commit(*, push: bool) -> None:
                        c_type = str(type_sel.value or "").strip()
                        c_subj = str(subject_in.value or "").strip()
                        if not c_type:
                            ui.notify("请选择提交类型 (type)", type="warning")
                            return
                        if not c_subj:
                            ui.notify("请填写简短标题 (subject)", type="warning")
                            return
                        c_scope = str(scope_in.value or "").strip()
                        c_ticket = str(ticket_in.value or "").strip()
                        c_body = str(body_in.value or "").strip()
                        msg = render_commit_message(
                            conventions.commit_template,
                            change_type=c_type,
                            scope=c_scope,
                            subject=c_subj,
                            ticket=c_ticket,
                            body=c_body,
                        )
                        try:
                            if hasattr(self.service, "save_session_commit_draft"):
                                await self.service.save_session_commit_draft(
                                    session.task_id,
                                    commit_type=c_type,
                                    commit_scope=c_scope,
                                    commit_subject=c_subj,
                                    commit_ticket=c_ticket,
                                    commit_body=c_body,
                                )
                            updated = await self.service.authorize_git_commit(
                                session.task_id,
                                msg,
                                push=push,
                            )
                            if updated.status == TaskStatus.WAITING_INPUT:
                                ui.notify(
                                    f"交付已拦截，请处理后重试: "
                                    f"{updated.error_message or '需要人工介入'}",
                                    type="warning",
                                )
                            elif push:
                                ui.notify("已安全提交并推送远端", type="positive")
                            else:
                                ui.notify("人工授权本地提交成功（未 push）", type="positive")
                            await self.on_data_changed()
                        except Exception as exc:
                            ui.notify(f"授权提交失败: {exc}", type="negative")

                    with ui.row().classes("w-full justify-end items-center gap-2 q-mt-xs"):
                        ui.button(
                            "✔ 仅本地提交",
                            on_click=lambda: _on_authorize_commit(push=False),
                        ).props("unelevated color=positive").set_enabled(
                            not is_busy and bool(session.worktree_path)
                        )
                        ui.button(
                            "↑ 提交并推送远端",
                            on_click=lambda: _on_authorize_commit(push=True),
                        ).props("unelevated color=primary").set_enabled(
                            not is_busy and bool(session.worktree_path)
                        )
            else:
                # 非 Git 项目：隐藏 Git 提交按钮，提供一键回滚本地备份
                ui.label(
                    "当前为非 Git 项目目录，不提供 Git 提交操作；可使用写前本地备份随时一键回滚。"
                ).classes("text-caption text-grey-7 q-mt-xs")
                with ui.row().classes("w-full items-center gap-2 q-mt-xs"):

                    async def _on_rollback() -> None:
                        try:
                            restored = await self.service.rollback_non_git_session(session.task_id)
                            ui.notify(
                                f"已从本地备份回滚 {len(restored)} 个文件",
                                type="positive",
                            )
                            await self.on_data_changed()
                        except Exception as exc:
                            ui.notify(f"回滚失败: {exc}", type="negative")

                    ui.button(
                        "↩ 一键回滚本地备份",
                        icon="restore",
                        on_click=_on_rollback,
                    ).props("unelevated color=warning").set_enabled(
                        not is_busy and bool(session.backup_dir)
                    )

    def _render_live_progress_card(self, session: TaskRecord) -> None:
        """渲染紧凑的「实时执行轨迹」卡片（运行态每 2 秒轮询刷新）。"""
        with ui.card().props("flat bordered").classes("w-full q-pa-sm bg-blue-1"):
            with ui.row().classes("w-full items-center justify-between gap-2"):
                with ui.row().classes("items-center gap-2"):
                    ui.spinner(size="xs", color="primary")
                    ui.label("实时执行轨迹").classes("text-subtitle2 font-semibold text-primary")
                refresh_btn = ui.button(icon="refresh").props(
                    "flat round dense size=sm color=primary"
                )
                refresh_btn.tooltip("刷新执行轨迹")

            progress_box = ui.column().classes("w-full gap-1 q-mt-xs")
            timer_ref: dict[str, ui.timer | None] = {"timer": None}

            def _format_entry(item: object) -> str:
                if isinstance(item, dict):
                    ts = str(item.get("ts") or "")[:19].replace("T", " ")
                    ev = str(item.get("event") or item.get("node_id") or "")
                    msg = str(
                        item.get("summary") or item.get("message") or item.get("detail") or ""
                    )
                    if not msg and item.get("payload"):
                        msg = json.dumps(item["payload"], ensure_ascii=False)[:140]
                    parts = [p for p in (f"[{ts}]" if ts else "", ev, msg) if p]
                    return " ".join(parts)
                return str(item)

            def _reload_progress() -> None:
                if getattr(progress_box, "is_deleted", False):
                    t = timer_ref["timer"]
                    if t is not None:
                        t.cancel()
                    return
                try:
                    progress_box.clear()
                    if not hasattr(self.service, "get_recent_progress"):
                        with progress_box:
                            ui.label("正在等待执行轨迹...").classes("text-caption text-grey-7")
                        return
                    entries = self.service.get_recent_progress(session.task_id, limit=8)
                    with progress_box:
                        if not entries:
                            ui.label("暂无最新执行轨迹，后台正在处理...").classes(
                                "text-caption text-grey-7"
                            )
                            return
                        for entry in entries:
                            ui.label(_format_entry(entry)).classes(
                                "text-caption font-mono text-grey-9 break-all"
                            )
                except RuntimeError:
                    t = timer_ref["timer"]
                    if t is not None:
                        t.cancel()

            refresh_btn.on_click(_reload_progress)
            _reload_progress()
            timer_ref["timer"] = ui.timer(2.0, _reload_progress)

    def _render_chat_input_bar(
        self,
        project: ProjectConfig,
        session: TaskRecord,
        *,
        is_busy: bool,
    ) -> None:
        can_edit_plan = session.snapshot is None
        current_focus = list(session.plan.focus_paths)

        with (
            ui.card()
            .props("flat bordered")
            .classes("w-full q-pa-sm bg-white shadow-1")
            .style("position: sticky; bottom: 0; z-index: 15;")
        ):
            # 可选关联模块/文件快捷入口（减少代理全仓 grep）
            with ui.row().classes("w-full items-center gap-2 flex-wrap q-mb-xs"):

                async def _add_focus_path(rel_path: str) -> None:
                    if rel_path in current_focus:
                        return
                    try:
                        await self.service.update_session_focus_paths(
                            session.task_id, [*current_focus, rel_path]
                        )
                        await self.on_data_changed()
                    except Exception as exc:
                        ui.notify(f"添加关联模块失败: {exc}", type="negative")

                def _on_pick_focus() -> None:
                    def _handle_selected(rel_path: str) -> None:
                        bg = asyncio.create_task(_add_focus_path(rel_path))
                        self._background_tasks.add(bg)
                        bg.add_done_callback(self._background_tasks.discard)

                    open_project_path_picker(
                        project_root=project.root_path,
                        title="选择关联模块或文件（优先 Read）",
                        on_select=_handle_selected,
                    )

                ui.button(
                    "📎 关联模块/文件（可选，减少 grep）",
                    on_click=_on_pick_focus,
                ).props("outline dense size=sm color=primary").set_enabled(
                    can_edit_plan and not is_busy
                )

                pending_atts = self._pending_attachments.setdefault(session.task_id, [])

                def _open_upload_dialog(tid: str = session.task_id) -> None:
                    up_dlg = ui.dialog()
                    with up_dlg, ui.card().classes("w-[480px] max-w-[92vw] gap-3"):
                        ui.label("上传需求附件（自动 L0→L1 预解析）").classes(
                            "text-subtitle1 font-semibold"
                        )
                        ui.label(
                            "支持 PDF / DOCX / XLSX / XLS / HTML / MD / TXT；"
                            "原件与清洗后 Markdown 仅只读落盘，注入对话的是精简 L1 摘要。"
                        ).classes("text-caption text-grey-7")

                        async def _handle_upload(e: object) -> None:
                            try:
                                file_obj = getattr(e, "file", None)
                                raw_name = (
                                    getattr(file_obj, "name", None)
                                    or getattr(e, "name", None)
                                    or "attachment"
                                )
                                if file_obj is not None and hasattr(file_obj, "read"):
                                    data = await file_obj.read()
                                else:
                                    content = getattr(e, "content", None)
                                    data = content.read() if content is not None else b""
                                att_root = self.service.temp_manager.ensure_temp_dir(tid) / (
                                    "attachments"
                                )
                                upload_dir = att_root / "uploads"
                                upload_dir.mkdir(parents=True, exist_ok=True)
                                saved = upload_dir / Path(str(raw_name)).name
                                saved.write_bytes(data)
                                parsed = parse_attachment(saved, att_root)
                                if not parsed.ok:
                                    ui.notify(f"附件解析失败：{parsed.error}", type="negative")
                                    return
                                self._pending_attachments.setdefault(tid, []).append(parsed)
                                up_dlg.close()
                                ui.notify(f"已解析附件：{parsed.source_name}", type="positive")
                                await self.on_data_changed()
                            except Exception as exc:
                                ui.notify(f"上传解析异常: {exc}", type="negative")

                        ui.upload(
                            label="选择或拖入需求文件",
                            auto_upload=True,
                            on_upload=_handle_upload,
                        ).props(
                            'accept=".pdf,.doc,.docx,.xls,.xlsx,.html,.htm,.md,.txt,.csv,.json"'
                        ).classes("w-full")
                        with ui.row().classes("w-full justify-end"):
                            ui.button("关闭", on_click=up_dlg.close).props("flat")
                    up_dlg.open()

                ui.button(
                    "📤 上传需求附件",
                    on_click=_open_upload_dialog,
                ).props("outline dense size=sm color=teal-8").set_enabled(
                    can_edit_plan and not is_busy
                )

                for att_item in list(pending_atts):

                    async def _remove_att(target_name: str = att_item.source_name) -> None:
                        cur = self._pending_attachments.get(session.task_id, [])
                        self._pending_attachments[session.task_id] = [
                            a for a in cur if a.source_name != target_name
                        ]
                        await self.on_data_changed()

                    with ui.row().classes(
                        "items-center gap-1 bg-teal-1 text-teal-10 q-px-sm q-py-xs rounded-borders"
                    ):
                        ui.label(f"📄 {att_item.source_name}").classes("text-caption")
                        if not is_busy:
                            ui.button(
                                icon="close",
                                on_click=_remove_att,
                            ).props("flat round dense size=xs color=teal-10")

                for path_item in current_focus:

                    async def _remove_focus(target_p: str = path_item) -> None:
                        remaining = [p for p in current_focus if p != target_p]
                        try:
                            await self.service.update_session_focus_paths(
                                session.task_id, remaining
                            )
                            await self.on_data_changed()
                        except Exception as exc:
                            ui.notify(f"移除关联路径失败: {exc}", type="negative")

                    with ui.row().classes(
                        "items-center gap-1 bg-blue-1 text-primary q-px-sm q-py-xs rounded-borders"
                    ):
                        ui.label(path_item).classes("text-caption font-mono")
                        if can_edit_plan and not is_busy:
                            ui.button(
                                icon="close",
                                on_click=_remove_focus,
                            ).props("flat round dense size=xs color=primary")

            with ui.row().classes("w-full items-end gap-2 no-wrap"):
                msg_in = (
                    ui.textarea(
                        label="输入本轮对齐说明（只读独立 Session）",
                        placeholder="直接描述开发需求、补充要求或确认方案...",
                    )
                    .props("outlined dense autogrow rows=2")
                    .classes("flex-1")
                )
                msg_in.set_enabled(not is_busy)

                async def _on_send() -> None:
                    text = str(msg_in.value or "").strip()
                    if not text:
                        ui.notify("请输入对话内容", type="warning")
                        return

                    tid = session.task_id
                    should_auto_title = (
                        not session.auto_titled and session.title.strip() in DEFAULT_SESSION_TITLES
                    )
                    self.state.busy_task_ids.add(tid)
                    await self.refresh()

                    # 首条消息发出后，后台异步生成简洁会话标题并刷新侧栏（不阻塞主对话）
                    if should_auto_title:

                        async def _auto_title_job() -> None:
                            try:
                                await self.service.generate_session_metadata(tid, text)
                                await self.on_data_changed()
                            except Exception:
                                pass

                        title_task = asyncio.create_task(_auto_title_job())
                        self._background_tasks.add(title_task)
                        title_task.add_done_callback(self._background_tasks.discard)

                    try:
                        atts = self._pending_attachments.pop(tid, [])
                        payload_text = text
                        if atts:
                            att_blocks = "\n\n".join(a.digest_md for a in atts if a.digest_md)
                            payload_text = (
                                f"{text}\n\n"
                                "## 随附需求文档（L1 精简切片，完整内容见上方路径按需 Read）\n"
                                f"{att_blocks}"
                            )
                        updated = await self.service.run_stage_turn(tid, payload_text)
                        if updated.status in {
                            TaskStatus.BLOCKED,
                            TaskStatus.WAITING_INPUT,
                            TaskStatus.FAILED,
                        }:
                            ui.notify(
                                f"本轮执行异常: {updated.error_message or updated.status.value}",
                                type="warning",
                            )
                    except Exception as exc:
                        ui.notify(f"发送消息失败: {exc}", type="negative")
                    finally:
                        self.state.busy_task_ids.discard(tid)
                        await self.on_data_changed()

                ui.button("发送", icon="send", on_click=_on_send).props(
                    "unelevated color=primary"
                ).set_enabled(not is_busy)

    def _render_details_drawer(
        self,
        project: ProjectConfig | None,
        session: TaskRecord | None,
    ) -> None:
        with ui.row().classes("w-full items-center justify-between"):
            with ui.row().classes("items-center gap-1"):
                ui.icon("engineering", color="primary")
                ui.label("工程细节抽屉").classes("text-subtitle1 font-semibold")
            ui.button(icon="close", on_click=self.on_toggle_details).props("flat round dense")

        ui.separator()

        if session is None or project is None:
            ui.label(
                "选中一个会话后，可在此查看阶段回执、硬闸门红绿灯、越界拦截记录与落盘日志。"
            ).classes("text-caption text-grey-7")
            return

        # 标签页：回执与隔离 | 只读 Debug 日志（debug.jsonl）
        with ui.tabs().props("dense align=left no-caps").classes("w-full") as dtabs:
            tab_receipts = ui.tab("回执与隔离", icon="receipt_long")
            tab_debug = ui.tab("Debug 日志", icon="bug_report")

        with ui.tab_panels(dtabs, value=tab_receipts).classes("w-full bg-transparent q-pa-none"):
            with ui.tab_panel(tab_receipts).classes("q-pa-none column gap-2"):
                with ui.card().props("flat bordered").classes("w-full q-pa-sm bg-grey-1"):
                    ui.label("运行隔离元数据").classes("text-caption font-semibold")
                    ui.label(f"Task ID: {session.task_id}").classes("text-caption font-mono")
                    ui.label(
                        f"当前修订: v{session.current_revision} · "
                        f"小修次数: {session.patch_count} · "
                        f"快照归档: {len(session.snapshot_history)} 份 · "
                        f"产物归档: {len(session.artifact_history)} 份"
                    ).classes("text-caption text-grey-8")
                    ui.label(f"安全边界（后台自动管控）: {SAFETY_BOUNDARY_SUMMARY}").classes(
                        "text-caption text-indigo-9"
                    )
                    if session.temp_dir:
                        ui.label(f"会话临时目录: {session.temp_dir}").classes(
                            "text-caption font-mono break-all"
                        )
                    if session.branch_name:
                        ui.label(f"Branch: {session.branch_name}").classes("text-caption font-mono")
                    if session.worktree_path:
                        ui.label(f"Worktree: {session.worktree_path}").classes(
                            "text-caption font-mono break-all"
                        )
                    if session.backup_dir:
                        ui.label(f"本地备份: {session.backup_dir}").classes(
                            "text-caption font-mono break-all"
                        )
                    if session.snapshot and session.snapshot.snapshot_assets_dir:
                        ui.label(f"冻结资产目录: {session.snapshot.snapshot_assets_dir}").classes(
                            "text-caption font-mono break-all"
                        )

                ui.label(f"阶段结构化回执（{len(session.receipts)}）").classes(
                    "text-subtitle2 font-semibold"
                )
                if not session.receipts:
                    ui.label("尚未产生任何节点回执。").classes("text-caption text-grey-7")
                else:
                    for idx, receipt in enumerate(reversed(session.receipts), start=1):
                        self._render_receipt_card(receipt, idx)

            with ui.tab_panel(tab_debug).classes("q-pa-none column gap-2"):
                self._render_debug_events_panel(session.task_id)

    def _render_debug_events_panel(self, task_id: str) -> None:
        """渲染只读 debug.jsonl 事件流面板（已脱敏，支持按类型筛选与刷新）。"""
        filter_opts = {
            "__all__": "全部事件",
            "stage_start": "stage_start",
            "stage_end": "stage_end",
            "gate_command_result": "gate_command_result",
            "plan_ir_parsed": "plan_ir_parsed",
            "plan_ir_error": "plan_ir_error",
        }
        with ui.row().classes("w-full items-center justify-between gap-2"):
            ev_filter = (
                ui.select(options=filter_opts, value="__all__", label="事件类型")
                .props("dense outlined")
                .classes("flex-1")
            )
            refresh_btn = (
                ui.button(icon="refresh").props("flat round dense").tooltip("刷新 Debug 日志")
            )

        container = ui.column().classes("w-full gap-2")

        def _reload() -> None:
            container.clear()
            raw_events = self.service.get_debug_events(task_id, limit=200)
            sel = str(ev_filter.value or "__all__")
            items = [e for e in reversed(raw_events) if sel == "__all__" or e.get("event") == sel]
            with container:
                ui.label(f"共 {len(items)} 条事件（只读 · 已脱敏）").classes(
                    "text-caption text-grey-7"
                )
                if not items:
                    ui.label("暂无 debug.jsonl 记录。").classes("text-caption text-grey-6")
                    return
                for ev in items:
                    ev_name = str(ev.get("event") or "event")
                    node_id = str(ev.get("node_id") or "-")
                    ts = str(ev.get("ts") or "")[:19].replace("T", " ")
                    payload_txt = json.dumps(ev.get("payload") or {}, ensure_ascii=False, indent=2)
                    with (
                        ui.expansion(
                            f"[{ts}] {ev_name} · {node_id}",
                            icon="terminal",
                        )
                        .props("dense")
                        .classes("w-full border rounded bg-grey-1 text-caption")
                    ):
                        ui.code(payload_txt, language="json").classes("w-full text-xs")

        refresh_btn.on_click(_reload)
        ev_filter.on("update:model-value", lambda _e: _reload())
        _reload()

    def _render_receipt_card(self, receipt: Receipt, seq: int) -> None:
        color = (
            "positive"
            if receipt.status == "ok"
            else ("warning" if receipt.status == "blocked" else "negative")
        )
        with ui.card().props("flat bordered").classes("w-full q-pa-sm"):
            kind_label, kind_color = RECEIPT_KIND_META.get(receipt.kind, (receipt.kind, "grey-6"))
            with ui.row().classes("w-full items-center justify-between gap-1 wrap"):
                with ui.row().classes("items-center gap-1"):
                    ui.label(f"#{seq} · {receipt.node_id}").classes("text-body2 font-semibold")
                    ui.badge(kind_label, color=kind_color).props("outline")
                    ui.badge(f"v{receipt.revision}", color="indigo-7").props("outline")
                ui.badge(receipt.status.upper(), color=color)

            if receipt.session_id:
                ui.label(f"Session: {receipt.session_id}").classes(
                    "text-caption text-grey-7 font-mono"
                )
            ui.label(receipt.summary).classes("text-caption q-mt-xs")

            if receipt.artifacts:
                ui.label(f"产物: {', '.join(receipt.artifacts)}").classes(
                    "text-caption text-grey-8 font-mono q-mt-xs break-all"
                )

            # 闸门校验红绿灯
            if receipt.gate_results:
                ui.separator().classes("q-my-xs")
                ui.label("确定性闸门红绿灯").classes("text-caption font-semibold")
                for gate in receipt.gate_results:
                    with ui.row().classes("w-full items-start gap-1 no-wrap"):
                        ui.icon(
                            "check_circle" if gate.passed else "cancel",
                            color="positive" if gate.passed else "negative",
                            size="16px",
                        )
                        ui.label(f"{gate.name}: {gate.summary}").classes("text-caption flex-1")

            # PreToolUse 越界拦截记录
            if receipt.blocked_writes:
                ui.separator().classes("q-my-xs")
                with ui.column().classes("w-full bg-red-1 q-pa-xs rounded gap-1"):
                    ui.label(f"PreToolUse 越界拦截（{len(receipt.blocked_writes)}）").classes(
                        "text-caption font-semibold text-negative"
                    )
                    for item in receipt.blocked_writes:
                        ui.label(item).classes("text-caption font-mono text-negative break-all")

            # 落盘日志路径与快捷预览
            if receipt.log_path:
                ui.separator().classes("q-my-xs")
                with ui.row().classes("w-full items-center justify-between gap-1 no-wrap"):
                    ui.label(receipt.log_path).classes(
                        "text-caption font-mono text-grey-7 truncate flex-1"
                    )

                    def _preview_log(lp: str = receipt.log_path or "") -> None:
                        p = Path(lp)
                        if not p.exists() or not p.is_file():
                            ui.notify(f"日志文件不存在: {lp}", type="warning")
                            return
                        text = p.read_text(encoding="utf-8", errors="replace")[:8000]
                        _open_code_dialog(f"节点原始日志 · {p.name}", text, language="text")

                    ui.button("查看日志", icon="article", on_click=_preview_log).props(
                        "flat dense size=xs color=primary"
                    )
