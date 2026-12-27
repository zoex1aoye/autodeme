# -*- mode: python ; coding: utf-8 -*-
"""autodeme 桌面客户端 PyInstaller --onedir 规范（Windows 优先，兼容 macOS / Linux）。

注意：codebuddy-agent-sdk 内置约 155 MB 的 codebuddy-headless 二进制，
务必保持 onedir 模式，严禁改为 onefile（避免每次启动重复解压 200+ MB）。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve().parent
ENTRY = str(ROOT / "packaging" / "desktop_entry.py")

datas = []
binaries = []
hiddenimports = []

for pkg in ("nicegui", "webview", "codebuddy_agent_sdk"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

for pkg in ("autodeme", "sqlglot", "pygls", "frontmatter", "jinja2", "pydantic"):
    hiddenimports += collect_submodules(pkg)
    datas += collect_data_files(pkg)

a = Analysis(
    [ENTRY],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "ruff", "tkinter"],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="autodeme",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # 桌面 GUI 模式不弹黑色控制台窗口
)

coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    name="autodeme",
)
