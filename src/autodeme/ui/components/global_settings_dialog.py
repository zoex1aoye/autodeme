"""全局设置弹窗：SDK 端点（独立增/改弹窗）、全局 LSP 预算（含 JDK 门禁）、本机工具链。"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from nicegui import ui

from autodeme.models import EndpointProfile, GlobalLspBudget, ToolchainEntry
from autodeme.semantic.env_detect import inspect_toolchain_path
from autodeme.ui.components.path_picker import open_local_path_picker
from autodeme.workflow.machine import OrchestratorService


async def open_global_settings_dialog(
    service: OrchestratorService,
    *,
    on_changed: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """打开全局设置弹窗：新建与编辑彻底分离，LSP Java 预算受本机 JDK 存在性门禁保护。"""
    profiles = await service.list_endpoint_profiles()
    budget = await service.get_global_lsp_budget()
    toolchains = await service.get_global_toolchains()
    dirty = {"value": False}

    def _parse_jdk_major(entry: ToolchainEntry) -> int | None:
        import re

        text = f"{entry.version or ''} {entry.name or ''}"
        m = re.search(r"\b1\.(\d+)(?:\.\d+)?\b", text)
        if m:
            return int(m.group(1))
        m2 = re.search(r"(?<!\.)\b(\d{1,2})(?:\.\d+)*\b", text)
        if m2:
            val = int(m2.group(1))
            if 5 <= val <= 40:
                return val
        return None

    def _inspect_jdtls_jdk() -> tuple[ToolchainEntry | None, ToolchainEntry | None]:
        """返回 `(可用的 JDK 17+ 运行时, 任意已存在的 JDK)`。"""
        jdks = [e for e in toolchains.entries if e.kind == "java" and Path(e.path).exists()]
        if not jdks:
            return None, None
        any_jdk = next((e for e in jdks if e.is_default), jdks[0])
        eligible: list[tuple[int, int, ToolchainEntry]] = []
        for e in jdks:
            major = _parse_jdk_major(e)
            if major is not None and major >= 17:
                eligible.append((1 if e.is_default else 0, major, e))
        if not eligible:
            return None, any_jdk
        eligible.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return eligible[0][2], any_jdk

    with (
        ui.dialog() as dlg,
        ui.card().classes("w-[760px] max-w-[96vw] max-h-[90vh] overflow-auto gap-3"),
    ):
        with ui.row().classes("w-full items-center justify-between"):
            with ui.row().classes("items-center gap-2"):
                ui.icon("settings", color="primary", size="22px")
                ui.label("全局设置").classes("text-h6 font-semibold")
            ui.button(icon="close", on_click=dlg.close).props("flat round dense")

        # ==================================================================
        # 1. SDK 端点（列表 + 独立新增/编辑弹窗）
        # ==================================================================
        def _open_endpoint_form(target_ep: EndpointProfile | None = None) -> None:
            is_edit = target_ep is not None
            with (
                ui.dialog() as ep_dlg,
                ui.card().classes("w-[560px] max-w-[94vw] gap-2"),
            ):
                ui.label("编辑 SDK 端点" if is_edit else "新增 SDK 端点").classes(
                    "text-subtitle1 font-semibold"
                )
                with ui.row().classes("w-full gap-2 wrap"):
                    name_in = (
                        ui.input(
                            label="端点名称",
                            value=target_ep.name if target_ep else "",
                            placeholder="例如：企业私有云端点",
                        )
                        .props("dense outlined")
                        .classes("flex-1 min-w-[200px]")
                    )
                    env_in = (
                        ui.select(
                            options={
                                "cloudhosted": "cloudhosted（国内/企业云）",
                                "default": "default（官方国际）",
                            },
                            value=target_ep.internet_env if target_ep else "cloudhosted",
                            label="网络环境",
                        )
                        .props("dense outlined")
                        .classes("w-52")
                    )
                with ui.row().classes("w-full gap-2 wrap items-center"):
                    url_in = (
                        ui.input(
                            label="Base URL（自动补齐 /v2）",
                            value=(target_ep.base_url or "") if target_ep else "",
                            placeholder="https://<enterprise>.example.com/v2",
                        )
                        .props("dense outlined")
                        .classes("flex-1 min-w-[240px]")
                    )
                    cur_model = target_ep.default_model if target_ep else "auto"
                    model_in = (
                        ui.select(
                            options={cur_model: f"{cur_model}（请先测试连通）"},
                            value=cur_model,
                            label="默认模型（测试连通后下拉）",
                        )
                        .props("dense outlined")
                        .classes("w-60")
                    )
                    model_in.disable()
                ep_probe_lbl = ui.label(
                    "提示：填好 Base URL / API Key 后点击「测试连通并拉取模型」，"
                    "连通成功后即可下拉选择默认模型。"
                ).classes("text-caption text-grey-7")
                key_in = (
                    ui.input(
                        label="API Key（可选，编辑时留空则保持不变）",
                        password=True,
                        password_toggle_button=True,
                    )
                    .props("dense outlined")
                    .classes("w-full")
                )
                def_chk = ui.checkbox(
                    "设为全局默认端点",
                    value=target_ep.is_default if target_ep else (not profiles),
                )

                async def _probe() -> None:
                    ienv = str(env_in.value or "default")
                    raw_url = str(url_in.value or "").strip().rstrip("/")
                    if ienv == "cloudhosted" and not raw_url:
                        ui.notify(
                            "请先填写 Base URL 后再测试连通（禁止隐式使用宿主默认端点）",
                            type="warning",
                        )
                        return
                    ep_env: dict[str, str] = {"CODEBUDDY_INTERNET_ENVIRONMENT": ienv}
                    if raw_url:
                        if not raw_url.endswith("/v2"):
                            raw_url = f"{raw_url}/v2"
                        ep_env["CODEBUDDY_BASE_URL"] = raw_url
                    api_key = str(key_in.value or "").strip() or None
                    if not api_key and target_ep and target_ep.secret_ref:
                        api_key = service.secret_vault.get_secret(target_ep.secret_ref)
                    if api_key:
                        ep_env["CODEBUDDY_API_KEY"] = api_key
                    ep_probe_lbl.text = "正在测试连通并拉取可用模型..."
                    probe_key = f"probe:{target_ep.endpoint_id if target_ep else raw_url or ienv}"
                    res = await service.model_catalog.list_models(
                        probe_key,
                        env_overrides=ep_env,
                        fallback_model=str(model_in.value or "auto"),
                        force_refresh=True,
                    )
                    opts = {
                        m.model_id: (
                            f"{m.name} ({m.model_id})"
                            + (f" — {m.description}" if m.description else "")
                        )
                        for m in res.models
                    }
                    if res.source == "live" and res.models:
                        model_in.options = opts
                        model_in.value = (
                            model_in.value if model_in.value in opts else res.models[0].model_id
                        )
                        model_in.enable()
                        model_in.update()
                        ep_probe_lbl.text = f"连通成功 · 已拉取 {len(res.models)} 个可用模型"
                        ep_probe_lbl.classes(replace="text-caption text-positive")
                        ui.notify(f"连通成功，已带出 {len(res.models)} 个模型", type="positive")
                    else:
                        model_in.disable()
                        ep_probe_lbl.text = f"未连通: {res.error or '请检查 Base URL / API Key'}"
                        ep_probe_lbl.classes(replace="text-caption text-warning")
                        ui.notify(ep_probe_lbl.text, type="warning")

                async def _save() -> None:
                    name = str(name_in.value or "").strip()
                    raw_url = str(url_in.value or "").strip()
                    if not name or not raw_url:
                        ui.notify("请填写端点名称与 Base URL", type="warning")
                        return
                    eid = target_ep.endpoint_id if target_ep else f"ep-{uuid.uuid4().hex[:6]}"
                    api_key = str(key_in.value or "").strip() or None
                    prof = EndpointProfile(
                        endpoint_id=eid,
                        name=name,
                        internet_env=str(env_in.value or "default"),
                        base_url=raw_url,
                        default_model=str(model_in.value or "auto").strip() or "auto",
                        secret_ref=target_ep.secret_ref if target_ep else None,
                        is_default=bool(def_chk.value),
                    )
                    try:
                        await service.save_endpoint_profile(prof, api_key=api_key)
                        profiles[:] = await service.list_endpoint_profiles()
                        dirty["value"] = True
                        ep_dlg.close()
                        render_list.refresh()
                        ui.notify(f"已保存端点「{name}」", type="positive")
                    except Exception as exc:
                        ui.notify(f"保存端点失败: {exc}", type="negative")

                with ui.row().classes("w-full justify-end gap-2 q-mt-xs"):
                    ui.button("取消", on_click=ep_dlg.close).props("flat size=sm")
                    ui.button(
                        "测试连通并拉取模型",
                        icon="wifi_tethering",
                        on_click=_probe,
                    ).props("outline color=primary size=sm")
                    save_btn = ui.button("保存", icon="save", on_click=_save).props(
                        "unelevated color=primary size=sm"
                    )

                def _sync_save_btn() -> None:
                    if str(name_in.value or "").strip() and str(url_in.value or "").strip():
                        save_btn.enable()
                    else:
                        save_btn.disable()

                _sync_save_btn()
                name_in.on("update:model-value", lambda _e: _sync_save_btn())
                url_in.on("update:model-value", lambda _e: _sync_save_btn())
            ep_dlg.open()

        with ui.card().props("flat bordered").classes("w-full q-pa-sm gap-2"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("SDK 端点").classes("text-subtitle2 font-semibold")
                ui.button(
                    "新增端点",
                    icon="add",
                    on_click=lambda: _open_endpoint_form(None),
                ).props("outline dense color=primary size=sm")

            list_box = ui.column().classes("w-full gap-1")

            @ui.refreshable
            def render_list() -> None:
                if not profiles:
                    ui.label("尚未配置 SDK 端点，点击右上角「+ 新增端点」添加。").classes(
                        "text-caption text-grey-6"
                    )
                    return
                for ep in profiles:
                    with (
                        ui.card().props("flat bordered").classes("w-full q-pa-sm bg-grey-1"),
                        ui.column().classes("w-full gap-1"),
                    ):
                        with ui.row().classes("w-full items-center justify-between gap-2"):
                            with ui.row().classes("items-center gap-2"):
                                ui.label(ep.name).classes("font-medium text-body2")
                                ui.badge(ep.internet_env, color="indigo-6").props("outline")
                                if ep.is_default:
                                    ui.badge("全局默认", color="teal-7")
                            with ui.row().classes("items-center gap-1"):
                                ui.button(
                                    icon="edit",
                                    on_click=lambda t=ep: _open_endpoint_form(t),
                                ).props("flat dense round size=sm color=primary").tooltip("编辑")
                                if not ep.is_default:

                                    async def _set_def(t: EndpointProfile = ep) -> None:
                                        await service.save_endpoint_profile(
                                            t.model_copy(update={"is_default": True})
                                        )
                                        profiles[:] = await service.list_endpoint_profiles()
                                        dirty["value"] = True
                                        render_list.refresh()

                                    ui.button("设为默认", on_click=_set_def).props(
                                        "flat dense size=sm color=primary"
                                    )

                                async def _del(eid: str = ep.endpoint_id) -> None:
                                    await service.delete_endpoint_profile(eid)
                                    profiles[:] = await service.list_endpoint_profiles()
                                    dirty["value"] = True
                                    render_list.refresh()

                                ui.button(icon="delete_outline", on_click=_del).props(
                                    "flat dense round size=sm color=negative"
                                )
                        key_status = "已配置 API Key" if ep.secret_ref else "复用登录态"
                        ui.label(
                            f"{ep.base_url or '(默认)'} · model={ep.default_model} · {key_status}"
                        ).classes("text-caption text-grey-7 font-mono break-all")

            with list_box:
                render_list()

        # ==================================================================
        # 2. 全局 LSP 预算（无可用 JDK 时自动禁用 jdtls 内存配置）
        # ==================================================================
        with ui.card().props("flat bordered").classes("w-full q-pa-sm gap-2"):
            with ui.row().classes("w-full items-center justify-between gap-2 flex-wrap"):
                with ui.row().classes("items-center gap-2"):
                    ui.icon("memory", color="primary", size="20px")
                    ui.label("全局 LSP 预算").classes("text-subtitle2 font-semibold")
                    jdk_badge = ui.badge("", color="grey-6")
                lsp_status_lbl = ui.label("").classes("text-caption text-grey-7 font-mono")

            jdk_hint_lbl = ui.label("").classes("text-caption")

            with ui.row().classes("w-full gap-2 wrap"):
                lsp_max_in = (
                    ui.number(
                        label="max_clients",
                        value=budget.max_clients,
                        min=1,
                        max=16,
                        step=1,
                        format="%.0f",
                    )
                    .props("dense outlined")
                    .classes("w-32")
                )
                lsp_mem_in = (
                    ui.number(
                        label="总内存预算（GB）",
                        value=round(budget.total_memory_mb / 1024, 1),
                        min=1,
                        max=64,
                        step=0.5,
                        format="%.1f",
                    )
                    .props("dense outlined")
                    .classes("w-40")
                )
                lsp_jdtls_in = (
                    ui.number(
                        label="单个 jdtls 内存（GB）",
                        value=round(budget.per_jdtls_mb / 1024, 1),
                        min=0.5,
                        max=8,
                        step=0.5,
                        format="%.1f",
                    )
                    .props("dense outlined")
                    .classes("w-40")
                )
                lsp_ttl_in = (
                    ui.number(
                        label="idle_ttl_seconds",
                        value=budget.idle_ttl_seconds,
                        min=60,
                        max=7200,
                        step=60,
                        format="%.0f",
                    )
                    .props("dense outlined")
                    .classes("w-40")
                )

            def _refresh_lsp_jdk_gate(cur_budget: GlobalLspBudget) -> None:
                jdtls_jdk, any_jdk = _inspect_jdtls_jdk()
                snap = service.get_lsp_status_snapshot()
                active = snap.get("active_count", 0)
                max_c = snap.get("max_clients", cur_budget.effective_max_clients())
                low_p = snap.get("low_priority_count", 0)
                lsp_status_lbl.text = (
                    f"生效并发上限: {cur_budget.effective_max_clients()} · "
                    f"活跃: {active}/{max_c} · 低优参考仓: {low_p}"
                )
                if jdtls_jdk is not None:
                    lsp_jdtls_in.enable()
                    jdk_badge.text = f"Java LSP 就绪 · {jdtls_jdk.name}"
                    jdk_badge.props(
                        remove="color=negative color=warning",
                        add="color=teal-7",
                    )
                    jdk_hint_lbl.text = ""
                elif any_jdk is not None:
                    major = _parse_jdk_major(any_jdk)
                    ver_lbl = f"JDK {major}" if major else any_jdk.name
                    lsp_jdtls_in.disable()
                    jdk_badge.text = f"需要 JDK 17+（当前仅 {ver_lbl}）"
                    jdk_badge.props(
                        remove="color=teal-7 color=negative",
                        add="color=warning",
                    )
                    jdk_hint_lbl.text = (
                        f"检测到 {ver_lbl}，但 jdtls 服务本身需要 JDK 17+ 才能运行"
                        "（不影响目标项目继续使用 JDK 8 编译）；请在下方「本机工具链」中添加 "
                        "JDK 17 或 21。"
                    )
                    jdk_hint_lbl.classes(replace="text-caption text-orange-9")
                else:
                    lsp_jdtls_in.disable()
                    jdk_badge.text = "未检测到 JDK"
                    jdk_badge.props(
                        remove="color=teal-7 color=warning",
                        add="color=negative",
                    )
                    jdk_hint_lbl.text = (
                        "本机未检测到可用 JDK，Java 语义服务（jdtls）配置已禁用；"
                        "请先在下方「本机工具链」中自动探测或添加 JDK 17+。"
                    )
                    jdk_hint_lbl.classes(replace="text-caption text-negative")

            _refresh_lsp_jdk_gate(budget)

            with ui.row().classes("w-full justify-end"):

                async def _save_lsp_budget() -> None:
                    nonlocal budget
                    total_mb = int(round(float(lsp_mem_in.value or 6.0) * 1024))
                    per_mb = int(round(float(lsp_jdtls_in.value or 2.0) * 1024))
                    new_budget = GlobalLspBudget(
                        max_clients=max(1, min(16, int(lsp_max_in.value or 4))),
                        total_memory_mb=max(1024, min(65536, total_mb)),
                        per_jdtls_mb=max(512, min(8192, per_mb)),
                        per_vtsls_mb=budget.per_vtsls_mb,
                        idle_ttl_seconds=max(60.0, min(7200.0, float(lsp_ttl_in.value or 600.0))),
                    )
                    budget = await service.save_global_lsp_budget(new_budget)
                    _refresh_lsp_jdk_gate(budget)
                    dirty["value"] = True
                    ui.notify(
                        f"已保存全局 LSP 预算（生效并发上限: {budget.effective_max_clients()}）",
                        type="positive",
                    )

                ui.button("保存 LSP 预算", icon="save", on_click=_save_lsp_budget).props(
                    "unelevated color=primary size=sm"
                )

        # ==================================================================
        # 3. 本机工具链（独立新增/编辑弹窗 + 自动识别类型与版本）
        # ==================================================================
        def _open_tc_form(target_tc: ToolchainEntry | None = None) -> None:
            is_edit = target_tc is not None
            with (
                ui.dialog() as tc_dlg,
                ui.card().classes("w-[520px] max-w-[94vw] gap-2"),
            ):
                ui.label("编辑工具链" if is_edit else "添加工具链").classes(
                    "text-subtitle1 font-semibold"
                )
                ui.label("只需浏览选择目录或可执行文件，类型与版本号将自动识别。").classes(
                    "text-caption text-grey-7"
                )
                tc_path_val = {"value": target_tc.path if target_tc else ""}
                tc_path_lbl = ui.label(tc_path_val["value"]).classes(
                    "text-caption font-mono text-grey-8 bg-grey-2 q-pa-xs rounded break-all w-full"
                )
                tc_path_lbl.set_visibility(bool(tc_path_val["value"]))

                def _set_tc_path(chosen: Path) -> None:
                    tc_path_val["value"] = str(chosen)
                    tc_path_lbl.text = str(chosen)
                    tc_path_lbl.set_visibility(True)

                with ui.row().classes("w-full items-center gap-2"):
                    ui.button(
                        "浏览选择",
                        icon="folder_open",
                        on_click=lambda: open_local_path_picker(
                            title="选择工具链目录或可执行文件（支持过滤与快捷跳转）",
                            start_dir=tc_path_val["value"] or None,
                            allow_files=True,
                            on_select=_set_tc_path,
                        ),
                    ).props("outline dense color=primary")
                tc_def_chk = ui.checkbox(
                    "设为该类型默认",
                    value=target_tc.is_default if target_tc else False,
                )

                async def _save_tc() -> None:
                    nonlocal toolchains
                    raw_path = tc_path_val["value"].strip()
                    if not raw_path:
                        ui.notify("请先通过「浏览选择」选取路径", type="warning")
                        return
                    detected = inspect_toolchain_path(
                        raw_path,
                        entry_id=target_tc.id if target_tc else None,
                        is_default=bool(tc_def_chk.value),
                    )
                    if detected is None:
                        ui.notify(
                            "未在该路径识别到 git / java / node / mvn 可执行文件",
                            type="warning",
                        )
                        return
                    toolchains = await service.upsert_toolchain_entry(detected)
                    _render_tc_list()
                    _refresh_lsp_jdk_gate(budget)
                    dirty["value"] = True
                    tc_dlg.close()
                    ui.notify(f"已自动识别并保存：{detected.name}", type="positive")

                with ui.row().classes("w-full justify-end gap-2"):
                    ui.button("取消", on_click=tc_dlg.close).props("flat size=sm")
                    ui.button("识别并保存", icon="save", on_click=_save_tc).props(
                        "unelevated color=primary size=sm"
                    )
            tc_dlg.open()

        with ui.card().props("flat bordered").classes("w-full q-pa-sm gap-2"):
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("本机工具链（Git / 多 Java / 多 Node / Maven）").classes(
                    "text-subtitle2 font-semibold"
                )
                with ui.row().classes("gap-2"):

                    async def _auto_scan_tc() -> None:
                        nonlocal toolchains
                        toolchains = await service.scan_and_merge_toolchains()
                        _render_tc_list()
                        _refresh_lsp_jdk_gate(budget)
                        dirty["value"] = True
                        ui.notify(
                            f"自动探测完成，当前共 {len(toolchains.entries)} 项工具链",
                            type="positive",
                        )

                    ui.button("自动探测", icon="search", on_click=_auto_scan_tc).props(
                        "outline dense color=primary size=sm"
                    )
                    ui.button(
                        "手动添加",
                        icon="add",
                        on_click=lambda: _open_tc_form(None),
                    ).props("outline dense color=secondary size=sm")

            tc_list_box = ui.column().classes("w-full gap-1")

            def _render_tc_list() -> None:
                tc_list_box.clear()
                with tc_list_box:
                    if not toolchains.entries:
                        ui.label("暂无工具链记录，点击「自动探测」或「手动添加」。").classes(
                            "text-caption text-grey-6"
                        )
                        return
                    for entry in toolchains.entries:
                        with (
                            ui.row()
                            .classes(
                                "w-full items-center justify-between q-pa-xs rounded bg-grey-1"
                            )
                            .style("flex-wrap: nowrap")
                        ):
                            with ui.column().classes("gap-0 flex-1 min-w-0"):
                                with ui.row().classes("items-center gap-1"):
                                    ui.badge(entry.kind, color="indigo-7").props("dense")
                                    ui.label(entry.name).classes("text-caption font-semibold")
                                    src_label = "自动" if entry.source == "auto" else "手动"
                                    ui.badge(src_label, color="blue-grey-5").props("outline")
                                    if entry.is_default:
                                        ui.badge("默认", color="teal-7")
                                    if not Path(entry.path).exists():
                                        ui.badge("路径失效", color="negative")
                                ui.label(entry.path).classes(
                                    "text-caption font-mono text-grey-7 break-all"
                                )
                            with ui.row().classes("gap-1"):
                                ui.button(
                                    icon="edit",
                                    on_click=lambda e=entry: _open_tc_form(e),
                                ).props("flat round dense size=sm").tooltip("编辑")

                                async def _del_entry(eid: str = entry.id) -> None:
                                    nonlocal toolchains
                                    toolchains = await service.delete_toolchain_entry(eid)
                                    _render_tc_list()
                                    _refresh_lsp_jdk_gate(budget)
                                    dirty["value"] = True

                                ui.button(
                                    icon="delete", color="negative", on_click=_del_entry
                                ).props("flat round dense size=sm")

            _render_tc_list()

        # 运行后端（Windows 桌面版：原生 / WSL2 探测与一键初始化）
        from autodeme.wsl import (
            DesktopBackendConfig,
            detect_wsl_distros,
            load_backend_config,
            probe_wsl_env,
            save_backend_config,
            setup_wsl_backend,
        )

        wsl_distros = detect_wsl_distros()
        backend_cfg = load_backend_config()
        if wsl_distros or backend_cfg.mode == "wsl":
            with ui.card().props("flat bordered").classes("w-full q-pa-sm gap-2"):
                ui.label("运行后端（Windows 桌面版）").classes("text-subtitle2 font-semibold")
                ui.label(
                    "选择在 Windows 本机运行或托管 WSL2 后端（重启桌面客户端后生效；"
                    "WSL 模式下建议将项目源码放在 WSL 原生目录）。"
                ).classes("text-caption text-grey-7")
                mode_sel = (
                    ui.select(
                        options={
                            "native": "Windows 本机原生",
                            "wsl": "WSL2 后端（推荐运行 CodeBuddy Client）",
                        },
                        value=backend_cfg.mode,
                        label="后端运行模式",
                    )
                    .props("dense outlined")
                    .classes("w-full")
                )
                distro_opts = {d: d for d in wsl_distros} or {"": "未检测到 WSL 发行版"}
                init_distro = (
                    backend_cfg.distro
                    if backend_cfg.distro in distro_opts
                    else next(iter(distro_opts))
                )
                distro_sel = (
                    ui.select(
                        options=distro_opts,
                        value=init_distro,
                        label="WSL 发行版",
                    )
                    .props("dense outlined")
                    .classes("w-full")
                )
                probe_row = ui.row().classes("w-full items-center gap-2 wrap")
                probe_badge = ui.badge("", color="grey-6")
                probe_msg = ui.label("").classes("text-caption text-grey-7 flex-1")

                with probe_row:
                    probe_badge.move(probe_row)
                    probe_msg.move(probe_row)

                action_row = ui.row().classes("w-full justify-end gap-2 wrap")
                init_online_btn = ui.button(
                    "一键初始化 WSL 环境",
                    icon="download",
                ).props("unelevated dense size=sm color=teal-8")
                init_offline_btn = ui.button(
                    "离线包安装...",
                    icon="folder_zip",
                ).props("outline dense size=sm color=grey-8")
                save_backend_btn = ui.button(
                    "保存后端设置",
                    icon="save",
                ).props("outline dense size=sm color=primary")
                with action_row:
                    init_offline_btn.move(action_row)
                    init_online_btn.move(action_row)
                    save_backend_btn.move(action_row)

                async def _refresh_wsl_probe() -> None:
                    is_wsl = str(mode_sel.value) == "wsl"
                    distro_sel.set_visibility(is_wsl)
                    probe_row.set_visibility(is_wsl)
                    init_online_btn.set_visibility(is_wsl)
                    init_offline_btn.set_visibility(is_wsl)
                    if not is_wsl:
                        save_backend_btn.enable()
                        return
                    chosen_d = str(distro_sel.value or "").strip()
                    if not chosen_d:
                        probe_badge.text = "不可用"
                        probe_badge.props("color=negative")
                        probe_msg.text = "未检测到可用 WSL 发行版"
                        init_online_btn.disable()
                        init_offline_btn.disable()
                        save_backend_btn.disable()
                        return
                    probe_badge.text = "探测中"
                    probe_badge.props("color=blue-grey-5")
                    probe_msg.text = f"正在检测 {chosen_d} ..."
                    status = await asyncio.to_thread(probe_wsl_env, chosen_d)
                    if status.ready:
                        probe_badge.text = "已就绪"
                        probe_badge.props("color=positive")
                        probe_msg.text = (
                            f"Python {status.python_version} · 已安装 ({status.autodeme_path})"
                        )
                        init_online_btn.disable()
                        init_offline_btn.enable()
                        save_backend_btn.enable()
                    elif status.python_ok and status.has_venv_module:
                        probe_badge.text = "未安装运行时"
                        probe_badge.props("color=warning")
                        probe_msg.text = (
                            f"Python {status.python_version} 可用，点击「一键初始化 WSL 环境」安装"
                        )
                        init_online_btn.enable()
                        init_offline_btn.enable()
                        save_backend_btn.disable()
                    else:
                        probe_badge.text = "需离线包或装 Python"
                        probe_badge.props("color=warning")
                        probe_msg.text = (
                            status.error or "宿主 WSL 缺少 Python 3.10+ / venv"
                        ) + "；可直接点击「离线包安装...」导入自包含运行时"
                        init_online_btn.disable()
                        init_offline_btn.enable()
                        save_backend_btn.disable()

                async def _run_wsl_setup(
                    *,
                    setup_mode: str,
                    bundle_path: str = "",
                ) -> None:
                    chosen_d = str(distro_sel.value or "").strip()
                    if not chosen_d:
                        return
                    with (
                        ui.dialog() as sdlg,
                        ui.card().classes("w-[560px] max-w-[94vw] gap-2"),
                    ):
                        ui.label(f"初始化 WSL2 环境 · {chosen_d}").classes(
                            "text-subtitle1 font-semibold"
                        )
                        step_lbl = ui.label(
                            "正在执行：1. 检查环境 → 2. 创建 venv → 3. 安装依赖 → 4. 冒烟验证..."
                        ).classes("text-caption text-grey-8")
                        spinner = ui.spinner(size="md", color="primary")
                        out_box = ui.column().classes("w-full")
                        done_row = ui.row().classes("w-full justify-end gap-2")
                        with done_row:
                            close_btn = ui.button("关闭", on_click=sdlg.close).props("flat size=sm")
                            close_btn.disable()
                    sdlg.open()
                    log_file = service.ledger.log_dir / "wsl_setup.log"
                    ok, log_text = await asyncio.to_thread(
                        setup_wsl_backend,
                        chosen_d,
                        mode="offline" if setup_mode == "offline" else "online",
                        bundle_win_path=bundle_path,
                        log_file=log_file,
                    )
                    spinner.set_visibility(False)
                    close_btn.enable()
                    with out_box:
                        with (
                            ui.expansion("查看初始化日志", icon="terminal")
                            .props("dense")
                            .classes("w-full border rounded")
                        ):
                            ui.code(log_text or "（无输出）", language="text").classes(
                                "w-full max-h-60 overflow-auto autodeme-code-wrap"
                            )
                    if ok:
                        step_lbl.text = "WSL2 运行时初始化完成！保存后重启桌面客户端即可生效。"
                        with done_row:

                            def _save_and_close() -> None:
                                save_backend_config(
                                    DesktopBackendConfig(
                                        mode="wsl",
                                        distro=chosen_d,
                                        python_bin=backend_cfg.python_bin,
                                    )
                                )
                                sdlg.close()
                                ui.notify(
                                    "已切换至 WSL2 后端（重启桌面客户端后生效）",
                                    type="positive",
                                )

                            ui.button(
                                "保存并切换至 WSL",
                                icon="check",
                                on_click=_save_and_close,
                            ).props("unelevated dense size=sm color=positive")
                        await _refresh_wsl_probe()
                    else:
                        step_lbl.text = (
                            "WSL2 初始化失败（原配置未修改），请展开日志排查或改用离线包安装。"
                        )
                        ui.notify("WSL2 初始化失败，请查看日志详情", type="negative")

                def _on_click_offline() -> None:
                    open_local_path_picker(
                        title="选择 WSL 离线包 (autodeme-wsl-bundle-linux-x64.tar.gz)",
                        allow_files=True,
                        on_select=lambda p: ui.timer(
                            0.01,
                            lambda: _run_wsl_setup(setup_mode="offline", bundle_path=str(p)),
                            once=True,
                        ),
                    )

                def _save_backend() -> None:
                    chosen_mode = "wsl" if str(mode_sel.value) == "wsl" else "native"
                    chosen_distro = (
                        str(distro_sel.value or "").strip() if chosen_mode == "wsl" else ""
                    )
                    save_backend_config(
                        DesktopBackendConfig(
                            mode=chosen_mode,  # type: ignore[arg-type]
                            distro=chosen_distro,
                            python_bin=backend_cfg.python_bin,
                        )
                    )
                    ui.notify("已保存运行后端配置（重启桌面客户端后生效）", type="positive")

                init_online_btn.on_click(
                    lambda: ui.timer(0.01, lambda: _run_wsl_setup(setup_mode="online"), once=True)
                )
                init_offline_btn.on_click(_on_click_offline)
                save_backend_btn.on_click(_save_backend)
                mode_sel.on_value_change(lambda _e: ui.timer(0.01, _refresh_wsl_probe, once=True))
                distro_sel.on_value_change(lambda _e: ui.timer(0.01, _refresh_wsl_probe, once=True))
                ui.timer(0.05, _refresh_wsl_probe, once=True)

        diag_debug_enabled = (
            await service.get_diagnostics_debug()
            if hasattr(service, "get_diagnostics_debug")
            else False
        )
        with ui.card().props("flat bordered").classes("w-full q-pa-sm gap-2"):
            with ui.row().classes("w-full items-center justify-between gap-2 wrap"):
                with ui.column().classes("gap-0"):
                    ui.label("诊断日志").classes("text-subtitle2 font-semibold")
                    ui.label(
                        "按天轮转并保留最近 7 天（自动脱敏，默认 INFO；排查问题时可开启 Debug）。"
                    ).classes("text-caption text-grey-7")
                debug_sw = ui.switch("启用 Debug 详细日志", value=diag_debug_enabled).props("dense")

            async def _on_toggle_debug(e) -> None:
                enabled = bool(e.value)
                try:
                    await service.set_diagnostics_debug(enabled)
                    ui.notify(
                        "已开启 Debug 详细日志（保留 7 天）"
                        if enabled
                        else "已恢复为 INFO 标准日志级别",
                        type="info",
                    )
                except Exception as exc:
                    ui.notify(f"切换日志级别失败: {exc}", type="negative")

            debug_sw.on_value_change(_on_toggle_debug)

            with ui.row().classes("w-full items-center justify-end gap-2"):

                def _open_logs_dir() -> None:
                    from autodeme.diagnostics import open_logs_directory

                    try:
                        target = open_logs_directory(service.ledger.log_dir)
                        ui.notify(f"已打开日志目录：{target}", type="info")
                    except Exception as exc:
                        ui.notify(f"打开日志目录失败: {exc}", type="negative")

                async def _export_diag_zip() -> None:
                    try:
                        zip_path = await service.export_diagnostics_package()
                        ui.notify(f"已导出诊断包：{zip_path}", type="positive")
                    except Exception as exc:
                        ui.notify(f"导出诊断包失败: {exc}", type="negative")

                ui.button(
                    "打开日志目录",
                    icon="folder_open",
                    on_click=_open_logs_dir,
                ).props("outline dense size=sm color=grey-8")
                ui.button(
                    "导出诊断包",
                    icon="archive",
                    on_click=_export_diag_zip,
                ).props("unelevated dense size=sm color=primary")

        with ui.row().classes("w-full justify-end"):
            ui.button("关闭", on_click=dlg.close).props("flat")

    async def _sync_if_dirty() -> None:
        if dirty["value"] and on_changed is not None:
            dirty["value"] = False
            await on_changed()

    dlg.on("hide", _sync_if_dirty)
    dlg.open()
