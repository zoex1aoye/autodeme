"""autodeme 只读多语言 LSP 底座单元测试（零网络、零真实 JDK 依赖）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from autodeme.compiler.compiler import PathGuard
from autodeme.semantic.base import ReadOnlyLspClient
from autodeme.semantic.env_detect import detect_project_languages, probe_lsp_environment
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.mcp_tools import build_lsp_tool_handlers
from autodeme.semantic.providers import build_jdtls_spec, build_vtsls_spec, resolve_server_specs
from autodeme.semantic.spec import (
    LspConfig,
    LspEnvProbeResult,
    LspServerSpec,
    LspToolStatus,
    SemanticDiagnostic,
    SemanticLocation,
    SemanticQueryResult,
    SemanticSymbol,
)

# 极简 stdio Mock LSP Server（纯标准库 JSON-RPC，启动毫秒级，零外部依赖）
_MOCK_LSP_SERVER_SOURCE = r"""
import json
import sys

def send(msg):
    body = json.dumps(msg).encode("utf-8")
    sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    sys.stdout.buffer.flush()

def read_msg():
    headers = {}
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        s = line.decode("ascii", errors="ignore").strip()
        if not s:
            break
        if ":" in s:
            k, v = s.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    raw = sys.stdin.buffer.read(length)
    return json.loads(raw.decode("utf-8"))

while True:
    req = read_msg()
    if req is None:
        break
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}
    if method == "initialize":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "capabilities": {
                    "textDocumentSync": 1,
                    "definitionProvider": True,
                    "referencesProvider": True,
                    "documentSymbolProvider": True,
                    "workspaceSymbolProvider": True,
                }
            },
        })
    elif method == "textDocument/didOpen":
        uri = params["textDocument"]["uri"]
        send({
            "jsonrpc": "2.0",
            "method": "textDocument/publishDiagnostics",
            "params": {
                "uri": uri,
                "diagnostics": [
                    {
                        "range": {
                            "start": {"line": 0, "character": 0},
                            "end": {"line": 0, "character": 5},
                        },
                        "severity": 1,
                        "source": "mock-lsp",
                        "code": "E001",
                        "message": "mock error diagnostic",
                    }
                ],
            },
        })
    elif method == "textDocument/documentSymbol":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": [
                {
                    "name": "DemoService",
                    "kind": 5,
                    "range": {
                        "start": {"line": 0, "character": 0},
                        "end": {"line": 2, "character": 1},
                    },
                    "selectionRange": {
                        "start": {"line": 0, "character": 6},
                        "end": {"line": 0, "character": 17},
                    },
                    "children": [],
                }
            ],
        })
    elif method == "workspace/symbol":
        uri = sys.argv[1] if len(sys.argv) > 1 else "file:///tmp/Demo.java"
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": [
                {
                    "name": "DemoService",
                    "kind": 5,
                    "location": {
                        "uri": uri,
                        "range": {
                            "start": {"line": 0, "character": 6},
                            "end": {"line": 0, "character": 17},
                        },
                    },
                }
            ],
        })
    elif method == "textDocument/definition":
        uri = params["textDocument"]["uri"]
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": [
                {
                    "uri": uri,
                    "range": {
                        "start": {"line": 0, "character": 6},
                        "end": {"line": 0, "character": 17},
                    },
                }
            ],
        })
    elif method == "textDocument/references":
        uri = params["textDocument"]["uri"]
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": [
                {
                    "uri": uri,
                    "range": {
                        "start": {"line": 1, "character": 4},
                        "end": {"line": 1, "character": 15},
                    },
                }
            ],
        })
    elif method == "textDocument/diagnostic":
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"kind": "full", "items": []},
        })
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": req_id, "result": None})
    elif method == "exit":
        break
    elif req_id is not None:
        send({"jsonrpc": "2.0", "id": req_id, "result": None})
"""


def _make_fake_probe(
    *,
    java_path: Path | None = None,
    lombok_path: Path | None = None,
    jdtls_path: Path | None = None,
    jdtls_kind: str = "launcher_jar",
    vtsls_path: Path | None = None,
) -> LspEnvProbeResult:
    return LspEnvProbeResult(
        java=LspToolStatus(
            name="java", found=java_path is not None, path=str(java_path) if java_path else None
        ),
        mvn=LspToolStatus(name="mvn", found=False),
        gradle=LspToolStatus(name="gradle", found=False),
        lombok=LspToolStatus(
            name="lombok",
            found=lombok_path is not None,
            path=str(lombok_path) if lombok_path else None,
        ),
        jdtls=LspToolStatus(
            name="jdtls",
            found=jdtls_path is not None,
            path=str(jdtls_path) if jdtls_path else None,
            detail=jdtls_kind if jdtls_path else None,
        ),
        node=LspToolStatus(name="node", found=False),
        vtsls=LspToolStatus(
            name="vtsls",
            found=vtsls_path is not None,
            path=str(vtsls_path) if vtsls_path else None,
        ),
    )


def test_env_detect_and_language_markers(tmp_path: Path) -> None:
    proj = tmp_path / "spring-vue"
    proj.mkdir()
    (proj / "pom.xml").write_text("<project/>", encoding="utf-8")
    (proj / "package.json").write_text('{"dependencies": {"vue": "^3.5.0"}}', encoding="utf-8")

    langs = detect_project_languages(proj)
    assert "java" in langs
    assert "typescript" in langs
    assert "vue" in langs

    # Monorepo 一级子目录（backend/ 与 frontend/）探测
    mono = tmp_path / "monorepo"
    (mono / "backend").mkdir(parents=True)
    (mono / "backend" / "pom.xml").write_text("<project/>", encoding="utf-8")
    (mono / "frontend").mkdir(parents=True)
    (mono / "frontend" / "package.json").write_text(
        '{"dependencies":{"vue":"^3.4"}}', encoding="utf-8"
    )
    mono_langs = detect_project_languages(mono)
    assert mono_langs == ["java", "typescript", "vue"]

    fake_jdk = tmp_path / "jdk" / "bin"
    fake_jdk.mkdir(parents=True)
    fake_java = fake_jdk / "java"
    fake_java.write_text("#!/bin/sh\n", encoding="utf-8")

    m2_lombok = tmp_path / "m2" / "org" / "projectlombok" / "lombok" / "1.18.48"
    m2_lombok.mkdir(parents=True)
    lombok_jar = m2_lombok / "lombok-1.18.48.jar"
    lombok_jar.write_bytes(b"jar")

    jdtls_home = tmp_path / "jdtls"
    (jdtls_home / "plugins").mkdir(parents=True)
    launcher = jdtls_home / "plugins" / "org.eclipse.equinox.launcher_1.6.900.jar"
    launcher.write_bytes(b"jar")

    cfg = LspConfig(java_home=str(tmp_path / "jdk"), jdtls_home=str(jdtls_home))
    probe = probe_lsp_environment(
        proj,
        cfg,
        environ={},
        which_fn=lambda _name: None,
        m2_repo=tmp_path / "m2",
        run_version=False,
    )
    assert probe.java.found and probe.java.source == "config.java_home"
    assert probe.lombok.found and probe.lombok.version == "1.18.48"
    assert probe.jdtls.found and probe.jdtls.detail == "launcher_jar"


def test_providers_jdtls_and_vtsls_specs(tmp_path: Path) -> None:
    ws = tmp_path / "app"
    ws.mkdir()
    (ws / "pom.xml").write_text("<project/>", encoding="utf-8")
    vue_plugin = ws / "node_modules" / "@vue" / "typescript-plugin"
    vue_plugin.mkdir(parents=True)

    fake_java = tmp_path / "jdk" / "bin" / "java"
    fake_java.parent.mkdir(parents=True)
    fake_java.write_text("", encoding="utf-8")

    lombok_jar = tmp_path / "lombok-1.18.48.jar"
    lombok_jar.write_bytes(b"jar")

    jdtls_home = tmp_path / "jdtls"
    (jdtls_home / "plugins").mkdir(parents=True)
    (jdtls_home / "config_mac_arm").mkdir(parents=True)
    launcher = jdtls_home / "plugins" / "org.eclipse.equinox.launcher_1.6.900.jar"
    launcher.write_bytes(b"jar")

    vtsls_bin = tmp_path / "vtsls"
    vtsls_bin.write_text("", encoding="utf-8")

    probe = _make_fake_probe(
        java_path=fake_java,
        lombok_path=lombok_jar,
        jdtls_path=launcher,
        jdtls_kind="launcher_jar",
        vtsls_path=vtsls_bin,
    )
    cfg = LspConfig(enabled=True)
    cache_root = tmp_path / "cache"

    jdtls_spec, jdtls_warns = build_jdtls_spec(ws, cfg, probe, cache_root=cache_root)
    assert jdtls_spec is not None and not jdtls_warns
    assert f"-javaagent:{lombok_jar}" in jdtls_spec.args
    assert "-data" in jdtls_spec.args
    assert str(cache_root / "jdtls-data") in jdtls_spec.workspace_data_dir

    vtsls_spec, vtsls_warns = build_vtsls_spec(ws, cfg, probe)
    assert vtsls_spec is not None and not vtsls_warns
    assert vtsls_spec.args == ["--stdio"]
    assert "vtsls" in vtsls_spec.initialization_options
    plugins = vtsls_spec.initialization_options["vtsls"]["tsserver"]["globalPlugins"]
    assert plugins[0]["name"] == "@vue/typescript-plugin"

    # 测试缺失工具链时的降级诊断
    empty_specs, empty_warns = resolve_server_specs(
        ws, cfg, env_probe=_make_fake_probe(), languages=["java"]
    )
    assert empty_specs == []
    assert empty_warns


async def test_readonly_lsp_client_end_to_end(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ws.mkdir()
    src_file = ws / "Demo.java"
    src_file.write_text("class DemoService {\n  void run() {}\n}\n", encoding="utf-8")

    mock_script = tmp_path / "mock_lsp.py"
    mock_script.write_text(_MOCK_LSP_SERVER_SOURCE, encoding="utf-8")

    spec = LspServerSpec(
        server_id="mock",
        languages=["java"],
        file_extensions=[".java"],
        command=sys.executable,
        args=[str(mock_script), src_file.resolve().as_uri()],
    )
    client = ReadOnlyLspClient(spec, ws, timeout_seconds=5.0)
    try:
        sym_doc = await client.find_symbol("Demo", file_path=src_file)
        assert sym_doc.ok and sym_doc.symbols[0].name == "DemoService"
        assert sym_doc.symbols[0].location.line == 1

        sym_ws = await client.find_symbol("Demo")
        assert sym_ws.ok and sym_ws.symbols[0].name == "DemoService"

        def_res = await client.definition(src_file, line=2, character=5)
        assert def_res.ok and def_res.locations[0].file_path == str(src_file.resolve())

        ref_res = await client.references(src_file, line=1, character=7)
        assert ref_res.ok and ref_res.locations[0].line == 2

        diag_res = await client.diagnostics(src_file)
        assert diag_res.ok and len(diag_res.diagnostics) == 1
        assert diag_res.diagnostics[0].severity == "error"
        assert diag_res.diagnostics[0].code == "E001"
    finally:
        await client.stop()
    assert not client.is_started


class _FakeLspClient:
    def __init__(self, spec: LspServerSpec, workspace_root: Path, timeout_seconds: float) -> None:
        self.spec = spec
        self.workspace_root = workspace_root
        self.timeout_seconds = timeout_seconds
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def find_symbol(
        self, query: str, file_path: str | Path | None = None
    ) -> SemanticQueryResult:
        inside = self.workspace_root / "Main.java"
        return SemanticQueryResult(
            ok=True,
            operation="find_symbol",
            server_id=self.spec.server_id,
            symbols=[
                SemanticSymbol(
                    name=f"{query}_in_{self.workspace_root.name}",
                    kind="class",
                    location=SemanticLocation(file_path=str(inside), line=1, character=1),
                ),
                SemanticSymbol(
                    name="SecretLeak",
                    kind="class",
                    location=SemanticLocation(file_path="/etc/passwd", line=1, character=1),
                ),
            ],
        )

    async def definition(
        self, file_path: str | Path, line: int, character: int
    ) -> SemanticQueryResult:
        return SemanticQueryResult(
            ok=True,
            operation="definition",
            server_id=self.spec.server_id,
            locations=[
                SemanticLocation(
                    file_path=str(self.workspace_root / "Main.java"), line=1, character=1
                ),
                SemanticLocation(file_path="/etc/hosts", line=1, character=1),
            ],
        )

    async def references(
        self,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        include_declaration: bool = False,
    ) -> SemanticQueryResult:
        return SemanticQueryResult(ok=True, operation="references", server_id=self.spec.server_id)

    async def diagnostics(self, file_path: str | Path | None = None) -> SemanticQueryResult:
        return SemanticQueryResult(
            ok=True,
            operation="diagnostics",
            server_id=self.spec.server_id,
            diagnostics=[
                SemanticDiagnostic(
                    file_path=str(self.workspace_root / "Main.java"),
                    severity="warning",
                    message="ok",
                    line=1,
                    character=1,
                ),
                SemanticDiagnostic(
                    file_path="/etc/secret.cfg",
                    severity="error",
                    message="leak",
                    line=1,
                    character=1,
                ),
            ],
        )


async def test_manager_worktree_isolation_and_mcp_path_guard(tmp_path: Path) -> None:
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    for wt in (wt1, wt2):
        wt.mkdir()
        (wt / "pom.xml").write_text("<project/>", encoding="utf-8")
        (wt / "Main.java").write_text("class Main {}\n", encoding="utf-8")

    created: list[_FakeLspClient] = []

    def factory(spec: LspServerSpec, root: Path, timeout: float) -> _FakeLspClient:
        c = _FakeLspClient(spec, root, timeout)
        created.append(c)
        return c

    # 使用 server override 提供测试命令，避免依赖真实 jdt.ls
    fake_java = tmp_path / "java"
    fake_java.write_text("", encoding="utf-8")
    fake_jdtls = tmp_path / "jdtls"
    fake_jdtls.write_text("", encoding="utf-8")
    cfg = LspConfig(
        enabled=True,
        java_home=str(fake_java),
        jdtls_home=str(fake_jdtls),
    )

    mgr = LspClientManager(client_factory=factory, cache_root=tmp_path / "cache")
    res1 = await mgr.query_symbol("p1", wt1, cfg, "Order")
    res2 = await mgr.query_symbol("p1", wt2, cfg, "Order")
    assert res1.ok and res2.ok
    assert len(created) == 2
    assert res1.symbols[0].name == "Order_in_wt1"
    assert res2.symbols[0].name == "Order_in_wt2"

    # 同一 workspace 复用
    await mgr.query_symbol("p1", wt1, cfg, "Order")
    assert len(created) == 2

    # MCP 工具双重 PathGuard 拦截
    guard = PathGuard(wt1, allowed_write_paths=[])
    handlers: dict[str, Any] = {
        h._tool_definition.name: h for h in build_lsp_tool_handlers(mgr, "p1", wt1, cfg, guard)
    }

    # 1. 输入路径越界被直接拦截
    blocked = await handlers["lsp_definition"](
        {"file_path": "../wt2/Main.java", "line": 1, "character": 1}
    )
    assert blocked["isError"] is True
    assert "越界" in blocked["content"][0]["text"]

    # 2. 输出结果中的 /etc/passwd 与 /etc/hosts 被过滤
    sym_out = await handlers["lsp_find_symbol"]({"query": "Order"})
    sym_payload = json.loads(sym_out["content"][0]["text"])
    assert sym_payload["filtered_out_of_bounds"] == 1
    assert all("/etc/" not in s["location"]["file_path"] for s in sym_payload["symbols"])

    def_out = await handlers["lsp_definition"](
        {"file_path": "Main.java", "line": 1, "character": 1}
    )
    def_payload = json.loads(def_out["content"][0]["text"])
    assert def_payload["filtered_out_of_bounds"] == 1
    assert len(def_payload["locations"]) == 1

    # 3. 生命周期回收
    assert await mgr.shutdown_workspace(wt1) == 1
    assert created[0].stopped and not created[1].stopped
    assert await mgr.aclose() == 1
    assert created[1].stopped


def test_cli_lsp_doctor(tmp_path: Path) -> None:
    proj = tmp_path / "demo"
    proj.mkdir()
    (proj / "package.json").write_text('{"name":"demo"}', encoding="utf-8")

    completed = subprocess.run(
        [sys.executable, "-m", "autodeme.cli", "lsp-doctor", "--project", str(proj), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0
    data = json.loads(completed.stdout)
    assert data["project_root"] == str(proj.resolve())
    assert "typescript" in data["detected_languages"]
    assert "env" in data


async def test_jdtls_cascaded_config_deep_merge_and_lru_eviction(tmp_path: Path) -> None:
    from autodeme.semantic.spec import LspServerOverride

    ws1 = tmp_path / "svc-a"
    ws2 = tmp_path / "svc-b"
    ws3 = tmp_path / "svc-c"
    for ws in (ws1, ws2, ws3):
        ws.mkdir()
        (ws / "pom.xml").write_text("<project/>", encoding="utf-8")

    fake_java = tmp_path / "jdk" / "bin" / "java"
    fake_java.parent.mkdir(parents=True)
    fake_java.write_text("", encoding="utf-8")

    m2_custom = tmp_path / "custom-m2"
    m2_lombok = m2_custom / "org" / "projectlombok" / "lombok" / "1.18.48"
    m2_lombok.mkdir(parents=True)
    (m2_lombok / "lombok-1.18.48.jar").write_bytes(b"jar")

    settings_xml = tmp_path / "settings.xml"
    settings_xml.write_text("<settings/>", encoding="utf-8")

    jdtls_home = tmp_path / "jdtls"
    (jdtls_home / "plugins").mkdir(parents=True)
    base_cfg = jdtls_home / "config_mac_arm"
    base_cfg.mkdir(parents=True)
    launcher = jdtls_home / "plugins" / "org.eclipse.equinox.launcher_1.6.900.jar"
    launcher.write_bytes(b"jar")

    cfg = LspConfig(
        enabled=True,
        jdtls_home=str(jdtls_home),
        java_home=str(tmp_path / "jdk"),
        jdtls_xmx="1G",
        max_clients=2,
        java_runtimes=[{"name": "JavaSE-17", "path": "/opt/jdk-17", "default": True}],
        maven_user_settings=str(settings_xml),
        maven_local_repo=str(m2_custom),
        servers={
            "jdtls": LspServerOverride(
                initialization_options={"settings": {"java": {"format": {"enabled": True}}}}
            )
        },
    )
    probe = probe_lsp_environment(ws1, cfg, environ={}, which_fn=lambda _n: None, run_version=False)
    assert probe.lombok.found and str(m2_custom) in str(probe.lombok.path)

    cache_root = tmp_path / "cache"
    spec1, warns1 = build_jdtls_spec(
        ws1, cfg, probe, cache_root=cache_root, override=cfg.servers["jdtls"]
    )
    spec2, warns2 = build_jdtls_spec(
        ws2, cfg, probe, cache_root=cache_root, override=cfg.servers["jdtls"]
    )
    assert spec1 is not None and not warns1
    assert spec2 is not None and not warns2

    # 1. Equinox 级联只读配置，且两个工作区 -configuration 路径不同
    assert "-Xmx1G" in spec1.args
    assert "-Dsun.zip.disableMemoryMapping=true" in spec1.args
    assert f"-Dmaven.repo.local={m2_custom.resolve()}" in spec1.args
    assert f"-Dosgi.sharedConfiguration.area={base_cfg}" in spec1.args
    assert "-Dosgi.sharedConfiguration.area.readOnly=true" in spec1.args
    assert "-Dosgi.configuration.cascaded=true" in spec1.args
    cfg1 = spec1.args[spec1.args.index("-configuration") + 1]
    cfg2 = spec2.args[spec2.args.index("-configuration") + 1]
    assert cfg1 != cfg2
    assert "jdtls-config" in cfg1 and "jdtls-config" in cfg2

    # 2. initialization_options 深度合并，既保留默认 autobuild=False 又含自定义项
    java_opts = spec1.initialization_options["settings"]["java"]
    assert java_opts["autobuild"]["enabled"] is False
    assert java_opts["format"]["enabled"] is True
    assert java_opts["configuration"]["runtimes"][0]["name"] == "JavaSE-17"
    assert java_opts["configuration"]["maven"]["userSettings"] == str(settings_xml.resolve())

    # 3. LRU 上限淘汰（max_clients=2）：访问 ws1 -> ws2 -> 再次访问 ws1 -> 启动 ws3，淘汰 ws2
    created: dict[str, _FakeLspClient] = {}

    def factory(spec: LspServerSpec, root: Path, timeout: float) -> _FakeLspClient:
        client = _FakeLspClient(spec, root, timeout)
        created[root.name] = client
        return client

    mgr = LspClientManager(client_factory=factory, cache_root=cache_root, max_clients=2)
    await mgr.query_symbol("p1", ws1, cfg, "A")
    await mgr.query_symbol("p2", ws2, cfg, "B")
    await mgr.query_symbol("p1", ws1, cfg, "A")  # 刷新 ws1 热度
    await mgr.query_symbol("p3", ws3, cfg, "C")  # 触发淘汰 ws2

    assert created["svc-b"].stopped is True
    assert created["svc-a"].stopped is False
    assert created["svc-c"].stopped is False

    # 4. 空闲 TTL 回收
    import asyncio as _asyncio

    await _asyncio.sleep(0.01)
    evicted = await mgr.evict_idle(ttl_seconds=0.001)
    assert evicted == 2
    assert created["svc-a"].stopped is True
    assert created["svc-c"].stopped is True
    assert await mgr.aclose() == 0


async def test_analyzer_generates_layered_markdown_and_edges(tmp_path: Path) -> None:
    from autodeme.semantic.analyzer import (
        analyze_java_module_with_client,
        render_analysis_markdown,
    )

    ws = tmp_path / "backend"
    ctrl_dir = ws / "mod-order/src/main/java/com/demo/order/controller"
    svc_dir = ws / "mod-order/src/main/java/com/demo/order/service"
    ctrl_dir.mkdir(parents=True)
    svc_dir.mkdir(parents=True)
    (ctrl_dir / "BidController.java").write_text("class BidController {}\n", encoding="utf-8")
    (svc_dir / "BidService.java").write_text("class BidService {}\n", encoding="utf-8")

    mock_script = tmp_path / "mock_lsp_analyze.py"
    mock_script.write_text(_MOCK_LSP_SERVER_SOURCE, encoding="utf-8")
    spec = LspServerSpec(
        server_id="mock",
        languages=["java"],
        file_extensions=[".java"],
        command=sys.executable,
        args=[str(mock_script), (ctrl_dir / "BidController.java").resolve().as_uri()],
    )
    client = ReadOnlyLspClient(spec, ws, timeout_seconds=5.0)
    try:
        report = await analyze_java_module_with_client(
            client, ws, ws / "mod-order", ready_timeout=0.05
        )
    finally:
        await client.stop()

    assert report.total_files == 2
    assert report.analyzed_files == 2
    assert report.failed_files == 0
    assert report.layers["controller"] == 1
    assert report.layers["service"] == 1

    md = render_analysis_markdown(report)
    assert "# 模块结构分析：mod-order" in md
    assert "| `controller` | 1 |" in md
    assert "DemoService" in md
