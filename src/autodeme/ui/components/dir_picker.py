"""轻量级服务端目录选择器弹窗（兼容本机浏览器、手机端局域网与远程访问）。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from nicegui import ui


def list_subdirectories(
    directory: Path,
    *,
    show_hidden: bool = False,
    query: str = "",
) -> list[tuple[Path, bool, bool]]:
    """列出指定目录下的子目录，返回 `(路径, 是否Git仓库, 是否含.codebuddy)` 列表。"""
    if not directory.exists() or not directory.is_dir():
        return []
    needle = query.strip().lower()
    items: list[tuple[Path, bool, bool]] = []
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        return []

    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        if not show_hidden and entry.name.startswith("."):
            continue
        if needle and needle not in entry.name.lower():
            continue
        try:
            is_git = (entry / ".git").exists()
            has_codebuddy = (entry / ".codebuddy").is_dir()
        except OSError:
            is_git = False
            has_codebuddy = False
        items.append((entry, is_git, has_codebuddy))
    return items


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.exists() and path.is_dir()
    except OSError:
        return False


_INTERNAL_SKIP_NAMES: frozenset[str] = frozenset({".git", ".autodeme", "__pycache__"})


def list_project_entries(
    directory: Path,
    *,
    show_hidden: bool = False,
    query: str = "",
) -> list[tuple[Path, bool]]:
    """列出项目目录内的子目录与文件（目录在前、文件在后），返回 `(路径, 是否目录)`。"""
    if not _safe_is_dir(directory):
        return []
    needle = query.strip().lower()
    dirs: list[tuple[Path, bool]] = []
    files: list[tuple[Path, bool]] = []
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name.lower())
    except PermissionError:
        return []

    for entry in entries:
        if entry.name in _INTERNAL_SKIP_NAMES:
            continue
        if not show_hidden and entry.name.startswith("."):
            continue
        if needle and needle not in entry.name.lower():
            continue
        try:
            if entry.is_dir():
                dirs.append((entry, True))
            elif entry.is_file():
                files.append((entry, False))
        except OSError:
            continue
    return [*dirs, *files]


def resolve_initial_directory(initial_path: str | Path | None = None) -> Path:
    """解析目录选择器的初始打开目录。"""
    if initial_path:
        candidate = Path(str(initial_path)).expanduser()
        if _safe_is_dir(candidate):
            return candidate.resolve()
        if _safe_is_dir(candidate.parent):
            return candidate.parent.resolve()
    cwd = Path.cwd().resolve()
    if _safe_is_dir(cwd):
        return cwd
    docs = Path.home() / "Documents"
    if _safe_is_dir(docs):
        return docs.resolve()
    return Path.home().resolve()


def open_directory_picker(
    *,
    initial_path: str | Path | None = None,
    title: str = "选择项目目录",
    on_select: Callable[[Path], None],
) -> None:
    """打开可视化目录浏览弹窗，支持一键进入子目录、识别 Git/.codebuddy 并点选返回。"""
    current_dir: list[Path] = [resolve_initial_directory(initial_path)]
    show_hidden_state: list[bool] = [False]
    query_state: list[str] = [""]

    with ui.dialog() as dlg, ui.card().classes("w-[640px] max-w-[95vw]"):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label(title).classes("text-h6 font-semibold")
            ui.button(icon="close", on_click=dlg.close).props("flat round dense")

        # 快捷入口栏
        with ui.row().classes("w-full items-center gap-1 flex-wrap"):

            def _go(target: Path) -> None:
                if _safe_is_dir(target):
                    current_dir[0] = target.resolve()
                    query_state[0] = ""
                    filter_in.value = ""
                    _render_list()
                else:
                    ui.notify(f"目录不可访问: {target}", type="warning")

            ui.button(
                "上一级", icon="arrow_upward", on_click=lambda: _go(current_dir[0].parent)
            ).props("outline dense size=sm")
            ui.button("主目录", icon="home", on_click=lambda: _go(Path.home())).props(
                "outline dense size=sm"
            )
            docs_dir = Path.home() / "Documents"
            if _safe_is_dir(docs_dir):
                ui.button("Documents", icon="folder_special", on_click=lambda: _go(docs_dir)).props(
                    "outline dense size=sm"
                )
            ui.button("当前工作区", icon="work", on_click=lambda: _go(Path.cwd())).props(
                "outline dense size=sm"
            )

            def _toggle_hidden(e) -> None:
                show_hidden_state[0] = bool(e.value)
                _render_list()

            ui.switch("隐藏目录", value=False, on_change=_toggle_hidden).props("dense").classes(
                "q-ml-auto text-caption"
            )

        # 当前路径展示与当前目录筛选
        path_banner = ui.label("").classes(
            "w-full text-caption bg-grey-2 q-pa-xs rounded-borders text-weight-medium break-all"
        )

        def _on_filter_change(e) -> None:
            query_state[0] = str(e.value or "")
            _render_list()

        filter_in = (
            ui.input(placeholder="按文件夹名快速筛选当前目录...", on_change=_on_filter_change)
            .props("outlined dense clearable")
            .classes("w-full")
        )

        # 可滚动子目录列表
        with (
            ui.scroll_area()
            .classes("w-full border rounded-borders bg-grey-1")
            .style("height: 300px;")
        ):
            list_col = ui.column().classes("w-full q-pa-xs gap-1")

        def _choose(target: Path) -> None:
            on_select(target.resolve())
            dlg.close()

        # 底部操作栏
        with ui.row().classes("w-full items-center justify-between q-mt-sm"):
            ui.button("取消", on_click=dlg.close).props("flat")
            select_current_btn = ui.button(
                "选择当前目录",
                icon="check",
                on_click=lambda: _choose(current_dir[0]),
            ).props("unelevated color=primary")

        def _render_list() -> None:
            cur = current_dir[0]
            path_banner.set_text(f"当前位置：{cur}")
            select_current_btn.set_text(f"选择当前目录 ({cur.name or str(cur)})")

            list_col.clear()
            subdirs = list_subdirectories(
                cur,
                show_hidden=show_hidden_state[0],
                query=query_state[0],
            )
            with list_col:
                if not subdirs:
                    ui.label(
                        "当前目录下没有可显示的子目录（可直接点击右下角选择当前目录）。"
                    ).classes("text-caption text-grey-6 q-pa-md")
                    return

                for subdir, is_git, has_codebuddy in subdirs:
                    with (
                        ui.row()
                        .classes(
                            "w-full items-center justify-between q-px-sm q-py-xs "
                            "bg-white rounded-borders border cursor-pointer hover:bg-blue-50"
                        )
                        .on("click", lambda _e=None, p=subdir: _go(p))
                    ):
                        with ui.row().classes("items-center gap-2 min-w-0 flex-1"):
                            ui.icon("folder", color="amber-8").classes("text-h6")
                            ui.label(subdir.name).classes("text-body2 truncate")
                            if is_git:
                                ui.badge("Git", color="positive").props("outline")
                            if has_codebuddy:
                                ui.badge(".codebuddy", color="primary").props("outline")
                        ui.button(
                            "选择",
                            on_click=lambda _e=None, p=subdir: _choose(p),
                        ).props("flat dense size=sm color=primary").on("click.stop", lambda: None)

        _render_list()

    dlg.open()


def open_project_path_picker(
    *,
    project_root: str | Path,
    title: str = "选择关联模块或文件",
    on_select: Callable[[str], None],
) -> None:
    """在指定项目根目录内浏览并选择子目录或文件，返回相对项目的 POSIX 路径（严禁越界）。"""
    root = Path(project_root).resolve(strict=False)
    current_dir: list[Path] = [root]
    show_hidden_state: list[bool] = [False]
    query_state: list[str] = [""]

    with (
        ui.dialog() as dlg,
        ui.card()
        .style("width: min(640px, 95vw); max-width: 95vw;")
        .classes("flex flex-col no-wrap overflow-hidden"),
    ):
        with ui.row().classes("w-full items-center justify-between shrink-0"):
            ui.label(title).classes("text-h6 font-semibold")
            ui.button(icon="close", on_click=dlg.close).props("flat round dense")

        with ui.row().classes("w-full items-center gap-1 flex-wrap shrink-0"):

            def _is_within_project(target: Path) -> bool:
                try:
                    resolved = target.resolve(strict=False)
                    return resolved == root or resolved.is_relative_to(root)
                except ValueError:
                    return False

            def _go(target: Path) -> None:
                if _safe_is_dir(target) and _is_within_project(target):
                    current_dir[0] = target.resolve()
                    query_state[0] = ""
                    filter_in.value = ""
                    _render_entries()
                else:
                    ui.notify("不能越出当前项目根目录", type="warning")

            up_btn = ui.button(
                "上一级",
                icon="arrow_upward",
                on_click=lambda: _go(current_dir[0].parent),
            ).props("outline dense size=sm")
            ui.button("项目根目录", icon="folder_special", on_click=lambda: _go(root)).props(
                "outline dense size=sm"
            )

            def _toggle_hidden(e) -> None:
                show_hidden_state[0] = bool(e.value)
                _render_entries()

            ui.switch("隐藏文件", value=False, on_change=_toggle_hidden).props("dense").classes(
                "q-ml-auto text-caption"
            )

        path_banner = ui.label("").classes(
            "w-full text-caption bg-grey-2 q-pa-xs rounded-borders font-mono break-all shrink-0"
        )

        def _on_filter_change(e) -> None:
            query_state[0] = str(e.value or "")
            _render_entries()

        filter_in = (
            ui.input(placeholder="按目录名或文件名快速筛选...", on_change=_on_filter_change)
            .props("outlined dense clearable")
            .classes("w-full shrink-0")
        )

        with (
            ui.scroll_area()
            .classes("w-full border rounded-borders bg-grey-1")
            .style("height: 300px;")
        ):
            list_col = ui.column().classes("w-full q-pa-xs gap-1")

        def _choose(target: Path) -> None:
            resolved = target.resolve(strict=False)
            if not _is_within_project(resolved):
                ui.notify("目标路径越界，无法选择", type="negative")
                return
            rel = resolved.relative_to(root).as_posix()
            if not rel or rel == ".":
                ui.notify("请选择项目内的具体模块目录或文件", type="warning")
                return
            on_select(rel)
            dlg.close()

        with ui.row().classes("w-full items-center justify-between q-mt-sm shrink-0"):
            ui.button("取消", on_click=dlg.close).props("flat")
            select_cur_btn = ui.button(
                "选择当前目录",
                icon="check",
                on_click=lambda: _choose(current_dir[0]),
            ).props("unelevated color=primary")

        def _render_entries() -> None:
            cur = current_dir[0]
            rel_cur = cur.relative_to(root).as_posix() if cur != root else "."
            path_banner.set_text(f"项目内路径：{rel_cur}")
            up_btn.set_enabled(cur != root)
            select_cur_btn.set_enabled(cur != root)
            select_cur_btn.set_text(
                f"选择当前目录 ({rel_cur})" if cur != root else "请进入子目录或点击条目选择"
            )

            list_col.clear()
            entries = list_project_entries(
                cur,
                show_hidden=show_hidden_state[0],
                query=query_state[0],
            )
            with list_col:
                if not entries:
                    ui.label("当前目录下没有可显示的子目录或文件。").classes(
                        "text-caption text-grey-6 q-pa-md"
                    )
                    return

                for entry, is_dir in entries:
                    row_cls = (
                        "w-full items-center justify-between q-px-sm q-py-xs "
                        "bg-white rounded-borders border hover:bg-blue-50 no-wrap gap-2"
                        + (" cursor-pointer" if is_dir else "")
                    )
                    row = ui.row().classes(row_cls)
                    if is_dir:
                        row.on("click", lambda _e=None, p=entry: _go(p))
                    with row:
                        with ui.row().classes("items-center gap-2 min-w-0 flex-1 no-wrap"):
                            ui.icon(
                                "folder" if is_dir else "description",
                                color="amber-8" if is_dir else "blue-grey-6",
                                size="20px",
                            )
                            ui.label(entry.name).classes("text-body2 truncate")
                        ui.button(
                            "选择",
                            on_click=lambda _e=None, p=entry: _choose(p),
                        ).props("flat dense size=sm color=primary").on("click.stop", lambda: None)

        _render_entries()

    dlg.open()
