"""autodeme 命令行入口：资产核验、账本任务查看与 NiceGUI 本地工作台启动。"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from autodeme.assets.git_verify import GitAssetVerifier
from autodeme.ledger.store import LedgerStore
from autodeme.models import AssetKind, AssetLink


async def _cmd_verify_assets(project_root: Path, paths: list[str]) -> int:
    verifier = GitAssetVerifier(project_root)
    links = [
        AssetLink(id=f"asset-{idx}", kind=AssetKind.RULE, rel_path=p)
        for idx, p in enumerate(paths, start=1)
    ]
    reports = await verifier.verify_all(links)
    print(json.dumps([r.model_dump() for r in reports], ensure_ascii=False, indent=2))
    has_error = any(r.state.value in {"broken_link", "out_of_bounds"} for r in reports)
    return 1 if has_error else 0


async def _cmd_list_tasks(db_path: Path) -> int:
    store = LedgerStore(db_path)
    await store.init()
    tasks = await store.list_tasks()
    summary = [
        {
            "task_id": t.task_id,
            "project_id": t.project_id,
            "title": t.title,
            "status": t.status.value,
            "current_stage_index": t.current_stage_index,
            "receipts": len(t.receipts),
            "updated_at": t.updated_at.isoformat(),
        }
        for t in tasks
    ]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_lsp_doctor(project_root: Path, languages: list[str] | None) -> int:
    """只读探测目标项目的语言栈、本机工具链与可用 LSP Server。"""
    from autodeme.semantic.manager import LspClientManager

    manager = LspClientManager()
    report = manager.doctor_project(project_root, languages=languages)
    print(json.dumps(report.model_dump(), ensure_ascii=False, indent=2))
    return 0


async def _cmd_lsp_analyze(
    project_root: Path,
    subpath: str,
    *,
    fmt: str,
    output: Path | None,
    max_files: int,
    digest: bool = False,
    focus_paths: list[str] | None = None,
    max_chars: int = 6000,
) -> int:
    """使用只读 LSP（jdt.ls）零 Token 批量分析目标 Java 模块并输出结构图谱或 L1 切片。"""
    from autodeme.semantic.analyzer import analyze_java_module, render_analysis_markdown
    from autodeme.semantic.context_producer import build_ranked_digest

    report = await analyze_java_module(project_root, subpath, max_files=max_files)
    if digest:
        digest_res = build_ranked_digest(
            report,
            focus_paths=focus_paths,
            max_chars=max_chars,
        )
        rendered = (
            digest_res.summary_md
            if fmt == "md"
            else json.dumps(digest_res.model_dump(), ensure_ascii=False, indent=2)
        )
    else:
        rendered = (
            render_analysis_markdown(report)
            if fmt == "md"
            else json.dumps(report.model_dump(), ensure_ascii=False, indent=2)
        )
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(rendered, encoding="utf-8")
        print(f"已写入分析报告：{output}（{report.analyzed_files}/{report.total_files} 文件）")
    else:
        print(rendered)
    return 0 if report.failed_files == 0 else 1


def _cmd_ui(
    *,
    host: str,
    port: int,
    db_path: Path,
    native: bool,
    show: bool,
    demo: bool,
    allow_lan: bool = False,
) -> int:
    """启动本地 NiceGUI 浏览器工作台或桌面客户端（桌面模式强制仅本机回环可见）。"""
    from autodeme.e2e.loopback import NetworkExposurePolicy, validate_bind_host
    from autodeme.ui.app import run_ui

    if native and allow_lan:
        raise ValueError("桌面客户端模式（--native）禁止开启局域网可见（--allow-lan）。")
    if native:
        policy = NetworkExposurePolicy.LOOPBACK_ONLY
        safe_host = validate_bind_host("127.0.0.1", policy=policy)
        effective_allow_lan = False
    else:
        policy = (
            NetworkExposurePolicy.LAN_ALLOWED if allow_lan else NetworkExposurePolicy.LOOPBACK_ONLY
        )
        safe_host = validate_bind_host(host, policy=policy)
        effective_allow_lan = allow_lan
    run_ui(
        host=safe_host,
        port=port,
        db_path=db_path,
        show=show,
        native=native,
        demo=demo,
        allow_lan=effective_allow_lan,
    )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="autodeme", description="autodeme 工作流编排器 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_verify = sub.add_parser("verify-assets", help="核验链接资产的路径安全边界与 Git/本地状态")
    p_verify.add_argument("--project", required=True, help="目标项目根目录")
    p_verify.add_argument("paths", nargs="+", help="项目内相对路径列表")

    p_tasks = sub.add_parser("tasks", help="查看本地账本中的任务/会话列表")
    p_tasks.add_argument(
        "--db",
        default=".autodeme/ledger.sqlite3",
        help="SQLite 账本路径（默认 .autodeme/ledger.sqlite3）",
    )

    p_lsp = sub.add_parser("lsp-doctor", help="只读探测目标项目的 LSP 工具链与可用服务器")
    p_lsp.add_argument("--project", required=True, help="目标项目根目录")
    p_lsp.add_argument(
        "--lang",
        action="append",
        dest="languages",
        choices=["java", "typescript", "vue"],
        help="可选，指定检测的语言（可多次传入；省略则自动识别）",
    )
    p_lsp.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 格式输出（默认即为 JSON）",
    )

    p_analyze = sub.add_parser("lsp-analyze", help="使用只读 LSP 零 Token 批量分析 Java 模块结构")
    p_analyze.add_argument("--project", required=True, help="目标项目根目录")
    p_analyze.add_argument(
        "--subpath", required=True, help="待分析模块相对路径（如 backend/services/order）"
    )
    p_analyze.add_argument(
        "--format", choices=["md", "json"], default="md", help="输出格式（默认 md）"
    )
    p_analyze.add_argument("--output", help="可选，将报告写入指定文件路径")
    p_analyze.add_argument(
        "--max-files", type=int, default=200, help="最多分析的源文件数（默认 200）"
    )
    p_analyze.add_argument(
        "--digest",
        action="store_true",
        help="输出经 NetworkX PageRank + 二分预算裁剪后的精简 L1 摘要",
    )
    p_analyze.add_argument(
        "--focus",
        action="append",
        dest="focus_paths",
        help="可选，聚焦文件/模块路径（可多次传入，提升其在 PageRank 中的权重）",
    )
    p_analyze.add_argument(
        "--max-chars",
        type=int,
        default=6000,
        help="L1 摘要最大字符预算（默认 6000）",
    )

    p_ui = sub.add_parser("ui", help="启动本地 NiceGUI 浏览器工作台")
    p_ui.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_ui.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_ui.add_argument(
        "--db",
        default=".autodeme/ledger.sqlite3",
        help="SQLite 账本路径（默认 .autodeme/ledger.sqlite3）",
    )
    p_ui.add_argument(
        "--native",
        action="store_true",
        help="使用本地桌面窗口模式（默认在系统浏览器打开）",
    )
    p_ui.add_argument(
        "--no-show",
        action="store_true",
        help="启动服务但不自动打开浏览器窗口",
    )
    p_ui.add_argument(
        "--demo",
        action="store_true",
        help="使用离线 FakeRunner 演示模式（无需网络与凭据即可试玩 UI）",
    )
    p_ui.add_argument(
        "--allow-lan",
        action="store_true",
        help="显式允许绑定非回环地址供局域网联调（生产/内网环境严禁开启）",
    )

    args = parser.parse_args()
    if args.command == "verify-assets":
        code = asyncio.run(_cmd_verify_assets(Path(args.project), args.paths))
        raise SystemExit(code)
    if args.command == "tasks":
        code = asyncio.run(_cmd_list_tasks(Path(args.db)))
        raise SystemExit(code)
    if args.command == "lsp-doctor":
        code = _cmd_lsp_doctor(Path(args.project), args.languages)
        raise SystemExit(code)
    if args.command == "lsp-analyze":
        code = asyncio.run(
            _cmd_lsp_analyze(
                Path(args.project),
                args.subpath,
                fmt=args.format,
                output=Path(args.output) if args.output else None,
                max_files=args.max_files,
                digest=bool(args.digest),
                focus_paths=args.focus_paths,
                max_chars=args.max_chars,
            )
        )
        raise SystemExit(code)
    if args.command == "ui":
        code = _cmd_ui(
            host=args.host,
            port=args.port,
            db_path=Path(args.db),
            native=bool(args.native),
            show=not bool(args.no_show),
            demo=bool(args.demo),
            allow_lan=bool(args.allow_lan),
        )
        raise SystemExit(code)


if __name__ == "__main__":
    main()
