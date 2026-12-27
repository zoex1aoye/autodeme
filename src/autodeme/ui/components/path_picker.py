"""通用本地目录/文件选择弹窗组件（浏览器模式可用，可选限制在项目根目录内）。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from nicegui import ui


def open_local_path_picker(
    *,
    title: str = "选择本地路径",
    start_dir: str | Path | None = None,
    root_limit: str | Path | None = None,
    allow_files: bool = False,
    on_select: Callable[[Path], None],
) -> None:
    """打开本地文件系统浏览弹窗；设置 root_limit 时严格限制不可浏览到根目录外。"""
    limit_path = Path(root_limit).resolve(strict=False) if root_limit else None
    raw_start = Path(start_dir).resolve(strict=False) if start_dir else (limit_path or Path.home())
    if raw_start.is_file():
        raw_start = raw_start.parent
    if not raw_start.is_dir():
        raw_start = limit_path if (limit_path and limit_path.is_dir()) else Path.home()
    if limit_path is not None:
        try:
            raw_start.relative_to(limit_path)
        except ValueError:
            raw_start = limit_path

    cur = {"dir": raw_start}

    with (
        ui.dialog() as dlg,
        ui.card().classes("w-[560px] max-w-[94vw] gap-2"),
    ):
        ui.label(title).classes("text-subtitle2 font-semibold")
        # 快捷跳转按钮，方便快速定位 /usr/bin/git、/opt/homebrew/bin、JDK 目录等
        quick_dirs: list[tuple[str, Path]] = [("主目录", Path.home())]
        if limit_path is None:
            for lbl, cand in (
                ("根目录 /", Path("/")),
                ("/usr/bin", Path("/usr/bin")),
                ("/opt/homebrew/bin", Path("/opt/homebrew/bin")),
                ("/Library/Java", Path("/Library/Java/JavaVirtualMachines")),
                ("Program Files", Path(r"C:\Program Files")),
            ):
                if cand.is_dir():
                    quick_dirs.append((lbl, cand))
        with ui.row().classes("w-full gap-1 wrap"):
            for q_lbl, q_path in quick_dirs:
                ui.button(
                    q_lbl,
                    on_click=lambda target=q_path: _go(target),
                ).props("outline dense size=xs color=blue-grey-7")
        cur_lbl = ui.label(str(cur["dir"])).classes("text-caption font-mono text-grey-8 break-all")
        filter_in = (
            ui.input(placeholder="输入关键字过滤文件/目录（例如 git、java、node）")
            .props("dense outlined clearable")
            .classes("w-full")
        )
        list_box = ui.column().classes("w-full max-h-72 overflow-auto gap-1")

        def _can_go_up(target: Path) -> bool:
            if target.parent == target:
                return False
            if limit_path is None:
                return True
            try:
                target.parent.relative_to(limit_path)
                return True
            except ValueError:
                return False

        def _render() -> None:
            cur_lbl.text = str(cur["dir"])
            kw = str(filter_in.value or "").strip().lower()
            list_box.clear()
            with list_box:
                if _can_go_up(cur["dir"]):
                    parent = cur["dir"].parent
                    ui.button(
                        "..（返回上一级）",
                        icon="arrow_upward",
                        on_click=lambda p=parent: _go(p),
                    ).props("flat dense align=left").classes("w-full")
                try:
                    items = list(cur["dir"].iterdir())
                except OSError:
                    items = []
                # 允许查看 .codebuddy 等隐藏目录/文件，仅过滤 .git 噪音
                dirs = sorted(
                    (
                        d
                        for d in items
                        if d.is_dir() and d.name != ".git" and (not kw or kw in d.name.lower())
                    ),
                    key=lambda x: x.name.lower(),
                )[:300]
                files = (
                    sorted(
                        (
                            f
                            for f in items
                            if f.is_file()
                            and f.name != ".DS_Store"
                            and (not kw or kw in f.name.lower())
                        ),
                        key=lambda x: x.name.lower(),
                    )[:500]
                    if allow_files
                    else []
                )
                for d in dirs:
                    ui.button(
                        d.name,
                        icon="folder",
                        on_click=lambda target=d: _go(target),
                    ).props("flat dense align=left").classes("w-full")
                for f in files:
                    ui.button(
                        f.name,
                        icon="description",
                        on_click=lambda target=f: _pick(target),
                    ).props("flat dense align=left color=indigo-8").classes("w-full")
                if not dirs and not files:
                    ui.label("（空目录或无匹配项）").classes("text-caption text-grey-6 q-pa-sm")

        filter_in.on("update:model-value", lambda _e: _render())

        def _go(target: Path) -> None:
            cur["dir"] = target.resolve(strict=False)
            _render()

        def _pick(target: Path) -> None:
            on_select(target.resolve(strict=False))
            dlg.close()

        _render()
        with ui.row().classes("w-full justify-end gap-2"):
            ui.button("取消", on_click=dlg.close).props("flat size=sm")
            ui.button(
                "选择当前目录",
                icon="check",
                on_click=lambda: _pick(cur["dir"]),
            ).props("unelevated color=primary size=sm")
    dlg.open()
