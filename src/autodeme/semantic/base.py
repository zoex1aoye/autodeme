"""基于 pygls v2 BaseLanguageClient 的严格只读异步 LSP 客户端封装。"""

from __future__ import annotations

import asyncio
import contextlib
import urllib.parse
import warnings
from pathlib import Path
from typing import Any

from lsprotocol import types
from pygls.lsp.client import BaseLanguageClient

from autodeme.semantic.spec import (
    LspServerSpec,
    SemanticDiagnostic,
    SemanticLocation,
    SemanticQueryResult,
    SemanticSymbol,
)

_SEVERITY_NAMES: dict[int, str] = {
    1: "error",
    2: "warning",
    3: "information",
    4: "hint",
}

_LANGUAGE_BY_EXT: dict[str, str] = {
    ".java": "java",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".vue": "vue",
    ".py": "python",
    ".rs": "rust",
    ".cs": "csharp",
}


def path_to_uri(path: str | Path) -> str:
    return Path(path).resolve(strict=False).as_uri()


def uri_to_path(uri: str) -> str:
    if not uri.startswith("file://"):
        return uri
    parsed = urllib.parse.urlparse(uri)
    raw = urllib.parse.unquote(parsed.path)
    return str(Path(raw).resolve(strict=False))


def _location_from_lsprotocol(loc: types.Location | types.LocationLink) -> SemanticLocation:
    if isinstance(loc, types.LocationLink):
        rng = loc.target_selection_range or loc.target_range
        uri = loc.target_uri
    else:
        rng = loc.range
        uri = loc.uri
    return SemanticLocation(
        file_path=uri_to_path(uri),
        line=rng.start.line + 1,
        character=rng.start.character + 1,
        end_line=rng.end.line + 1,
        end_character=rng.end.character + 1,
    )


def _symbol_kind_name(kind: Any) -> str:
    name = getattr(kind, "name", None)
    if isinstance(name, str):
        return name.lower()
    return str(kind)


def _flatten_document_symbols(
    items: list[types.DocumentSymbol | types.SymbolInformation],
    file_path: str,
    container: str | None = None,
) -> list[SemanticSymbol]:
    result: list[SemanticSymbol] = []
    for item in items:
        if isinstance(item, types.DocumentSymbol):
            rng = item.selection_range or item.range
            result.append(
                SemanticSymbol(
                    name=item.name,
                    kind=_symbol_kind_name(item.kind),
                    container_name=container,
                    location=SemanticLocation(
                        file_path=file_path,
                        line=rng.start.line + 1,
                        character=rng.start.character + 1,
                        end_line=rng.end.line + 1,
                        end_character=rng.end.character + 1,
                    ),
                )
            )
            if item.children:
                result.extend(
                    _flatten_document_symbols(
                        list(item.children),
                        file_path,
                        container=item.name,
                    )
                )
        else:
            result.append(
                SemanticSymbol(
                    name=item.name,
                    kind=_symbol_kind_name(item.kind),
                    container_name=item.container_name,
                    location=_location_from_lsprotocol(item.location),
                )
            )
    return result


class ReadOnlyLspClient:
    """只读 LSP 客户端：仅暴露 find_symbol / definition / references / diagnostics。"""

    def __init__(
        self,
        spec: LspServerSpec,
        workspace_root: str | Path,
        *,
        timeout_seconds: float = 15.0,
    ) -> None:
        self.spec = spec
        self.workspace_root = Path(workspace_root).resolve(strict=False)
        self.timeout_seconds = timeout_seconds
        self._client = BaseLanguageClient("autodeme-lsp", "0.1.0")
        self._started = False
        self._lock = asyncio.Lock()
        self._open_uris: set[str] = set()
        self._diagnostics_by_uri: dict[str, list[SemanticDiagnostic]] = {}
        self._service_ready = asyncio.Event()
        self.last_status_message: str = ""

        # 上游 pygls 2.1.1 在 Python 3.15 下调用已弃用的 asyncio.iscoroutinefunction；
        # 仅在通知分发处局部忽略该单条上游警告，避免 `-W error` 下中断 publishDiagnostics。
        _orig_handle_notification = self._client.protocol._handle_notification

        def _handle_notification_safe(method_name: str, params: Any) -> Any:
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    message=r"'asyncio\.iscoroutinefunction' is deprecated",
                    category=DeprecationWarning,
                )
                return _orig_handle_notification(method_name, params)

        self._client.protocol._handle_notification = _handle_notification_safe  # type: ignore[method-assign]

        # 静音 jdt.ls 的 language/status 自定义通知，并据此跟踪 ServiceReady 状态
        @self._client.feature("language/status")
        def _on_language_status(params: Any) -> None:
            if isinstance(params, dict):
                status_type = str(params.get("type", ""))
                msg = str(params.get("message", ""))
            else:
                status_type = str(getattr(params, "type", ""))
                msg = str(getattr(params, "message", ""))
            self.last_status_message = msg or status_type
            if status_type in ("ServiceReady", "Started") or "Ready" in msg:
                self._service_ready.set()

        # 静音 jdt.ls 的 client/registerCapability 动态能力注册请求（只读客户端无需动态注册）
        @self._client.feature("client/registerCapability")
        def _on_register_capability(_params: Any) -> None:
            return None

        @self._client.feature(types.TEXT_DOCUMENT_PUBLISH_DIAGNOSTICS)
        def _on_publish_diagnostics(params: types.PublishDiagnosticsParams) -> None:
            file_path = uri_to_path(params.uri)
            items: list[SemanticDiagnostic] = []
            for diag in params.diagnostics:
                sev_val = int(diag.severity.value) if diag.severity is not None else 2
                items.append(
                    SemanticDiagnostic(
                        file_path=file_path,
                        severity=_SEVERITY_NAMES.get(sev_val, "warning"),
                        message=diag.message,
                        line=diag.range.start.line + 1,
                        character=diag.range.start.character + 1,
                        source=diag.source,
                        code=str(diag.code) if diag.code is not None else None,
                    )
                )
            self._diagnostics_by_uri[params.uri] = items

    async def wait_ready(self, timeout: float = 60.0) -> bool:
        """等待语言服务器（如 jdt.ls）报告 ServiceReady；超时返回 False 不抛错。"""
        if self._service_ready.is_set():
            return True
        try:
            await asyncio.wait_for(self._service_ready.wait(), timeout=timeout)
            return True
        except TimeoutError:
            return False

    @property
    def is_started(self) -> bool:
        return self._started

    async def start(self) -> None:
        """启动 stdio 语言服务器并完成 initialize/initialized 握手。"""
        async with self._lock:
            if self._started:
                return
            if self.spec.workspace_data_dir:
                Path(self.spec.workspace_data_dir).mkdir(parents=True, exist_ok=True)
            await self._client.start_io(
                self.spec.command,
                *self.spec.args,
                env=self.spec.env or None,
                cwd=str(self.workspace_root),
            )
            root_uri = path_to_uri(self.workspace_root)
            params = types.InitializeParams(
                capabilities=types.ClientCapabilities(
                    text_document=types.TextDocumentClientCapabilities(
                        synchronization=types.TextDocumentSyncClientCapabilities(),
                        definition=types.DefinitionClientCapabilities(link_support=True),
                        references=types.ReferenceClientCapabilities(),
                        document_symbol=types.DocumentSymbolClientCapabilities(
                            hierarchical_document_symbol_support=True
                        ),
                        publish_diagnostics=types.PublishDiagnosticsClientCapabilities(),
                    ),
                    workspace=types.WorkspaceClientCapabilities(
                        symbol=types.WorkspaceSymbolClientCapabilities(),
                        workspace_folders=True,
                    ),
                ),
                root_uri=root_uri,
                workspace_folders=[
                    types.WorkspaceFolder(uri=root_uri, name=self.workspace_root.name)
                ],
                initialization_options=self.spec.initialization_options or None,
            )
            await asyncio.wait_for(
                self._client.initialize_async(params),
                timeout=self.timeout_seconds,
            )
            self._client.initialized(types.InitializedParams())
            self._started = True

    async def stop(self) -> None:
        """优雅关闭语言服务器，带超时保护避免残留僵尸子进程。"""
        async with self._lock:
            if not self._started:
                return
            for uri in list(self._open_uris):
                with contextlib.suppress(Exception):
                    self._client.text_document_did_close(
                        types.DidCloseTextDocumentParams(
                            text_document=types.TextDocumentIdentifier(uri=uri)
                        )
                    )
            self._open_uris.clear()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._client.shutdown_async(None), timeout=3.0)
            with contextlib.suppress(Exception):
                self._client.exit(None)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._client.stop(), timeout=3.0)
            proc = getattr(self._client, "_server", None)
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
            self._started = False

    def _ensure_open(self, file_path: Path) -> str:
        resolved = file_path.resolve(strict=False)
        uri = path_to_uri(resolved)
        if uri not in self._open_uris and resolved.is_file():
            text = resolved.read_text(encoding="utf-8", errors="replace")
            lang_id = _LANGUAGE_BY_EXT.get(resolved.suffix.lower(), "plaintext")
            self._client.text_document_did_open(
                types.DidOpenTextDocumentParams(
                    text_document=types.TextDocumentItem(
                        uri=uri,
                        language_id=lang_id,
                        version=1,
                        text=text,
                    )
                )
            )
            self._open_uris.add(uri)
        return uri

    def _resolve_target(self, file_path: str | Path) -> Path:
        p = Path(file_path)
        return (p if p.is_absolute() else (self.workspace_root / p)).resolve(strict=False)

    async def find_symbol(
        self,
        query: str,
        file_path: str | Path | None = None,
    ) -> SemanticQueryResult:
        """查询符号：指定 file_path 时查 documentSymbol，否则查 workspace/symbol。"""
        try:
            await self.start()
            if file_path is not None:
                target = self._resolve_target(file_path)
                uri = self._ensure_open(target)
                resp = await asyncio.wait_for(
                    self._client.text_document_document_symbol_async(
                        types.DocumentSymbolParams(
                            text_document=types.TextDocumentIdentifier(uri=uri)
                        )
                    ),
                    timeout=self.timeout_seconds,
                )
                symbols = _flatten_document_symbols(list(resp or []), str(target))
                if query:
                    q_lower = query.lower()
                    symbols = [s for s in symbols if q_lower in s.name.lower()]
            else:
                resp = await asyncio.wait_for(
                    self._client.workspace_symbol_async(types.WorkspaceSymbolParams(query=query)),
                    timeout=self.timeout_seconds,
                )
                symbols = []
                for item in resp or []:
                    loc = item.location
                    if isinstance(loc, types.Location):
                        sem_loc = _location_from_lsprotocol(loc)
                    else:
                        sem_loc = SemanticLocation(
                            file_path=uri_to_path(loc.uri),
                            line=1,
                            character=1,
                        )
                    symbols.append(
                        SemanticSymbol(
                            name=item.name,
                            kind=_symbol_kind_name(item.kind),
                            container_name=item.container_name,
                            location=sem_loc,
                        )
                    )
            return SemanticQueryResult(
                ok=True,
                operation="find_symbol",
                server_id=self.spec.server_id,
                symbols=symbols,
            )
        except Exception as exc:
            return SemanticQueryResult(
                ok=False,
                operation="find_symbol",
                server_id=self.spec.server_id,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def definition(
        self,
        file_path: str | Path,
        line: int,
        character: int,
    ) -> SemanticQueryResult:
        """跳转到定义（输入 line/character 为 1-indexed）。"""
        try:
            await self.start()
            target = self._resolve_target(file_path)
            uri = self._ensure_open(target)
            pos = types.Position(line=max(0, line - 1), character=max(0, character - 1))
            resp = await asyncio.wait_for(
                self._client.text_document_definition_async(
                    types.DefinitionParams(
                        text_document=types.TextDocumentIdentifier(uri=uri),
                        position=pos,
                    )
                ),
                timeout=self.timeout_seconds,
            )
            locations: list[SemanticLocation] = []
            if resp is not None:
                raw_items = list(resp) if isinstance(resp, list | tuple) else [resp]
                locations = [_location_from_lsprotocol(item) for item in raw_items]
            return SemanticQueryResult(
                ok=True,
                operation="definition",
                server_id=self.spec.server_id,
                locations=locations,
            )
        except Exception as exc:
            return SemanticQueryResult(
                ok=False,
                operation="definition",
                server_id=self.spec.server_id,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def references(
        self,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        include_declaration: bool = False,
    ) -> SemanticQueryResult:
        """查找引用（输入 line/character 为 1-indexed）。"""
        try:
            await self.start()
            target = self._resolve_target(file_path)
            uri = self._ensure_open(target)
            pos = types.Position(line=max(0, line - 1), character=max(0, character - 1))
            resp = await asyncio.wait_for(
                self._client.text_document_references_async(
                    types.ReferenceParams(
                        text_document=types.TextDocumentIdentifier(uri=uri),
                        position=pos,
                        context=types.ReferenceContext(include_declaration=include_declaration),
                    )
                ),
                timeout=self.timeout_seconds,
            )
            locations = [_location_from_lsprotocol(item) for item in (resp or [])]
            return SemanticQueryResult(
                ok=True,
                operation="references",
                server_id=self.spec.server_id,
                locations=locations,
            )
        except Exception as exc:
            return SemanticQueryResult(
                ok=False,
                operation="references",
                server_id=self.spec.server_id,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def diagnostics(
        self,
        file_path: str | Path | None = None,
    ) -> SemanticQueryResult:
        """读取诊断信息（优先返回 publishDiagnostics 缓存，指定文件时按需拉取）。"""
        try:
            await self.start()
            if file_path is not None:
                target = self._resolve_target(file_path)
                uri = self._ensure_open(target)
                cached = self._diagnostics_by_uri.get(uri)
                if cached is not None:
                    return SemanticQueryResult(
                        ok=True,
                        operation="diagnostics",
                        server_id=self.spec.server_id,
                        diagnostics=list(cached),
                    )
                with contextlib.suppress(Exception):
                    report = await asyncio.wait_for(
                        self._client.text_document_diagnostic_async(
                            types.DocumentDiagnosticParams(
                                text_document=types.TextDocumentIdentifier(uri=uri)
                            )
                        ),
                        timeout=min(self.timeout_seconds, 5.0),
                    )
                    items = getattr(report, "items", None) or []
                    parsed: list[SemanticDiagnostic] = []
                    for diag in items:
                        sev_val = int(diag.severity.value) if diag.severity is not None else 2
                        parsed.append(
                            SemanticDiagnostic(
                                file_path=str(target),
                                severity=_SEVERITY_NAMES.get(sev_val, "warning"),
                                message=diag.message,
                                line=diag.range.start.line + 1,
                                character=diag.range.start.character + 1,
                                source=diag.source,
                                code=str(diag.code) if diag.code is not None else None,
                            )
                        )
                    self._diagnostics_by_uri[uri] = parsed
                    return SemanticQueryResult(
                        ok=True,
                        operation="diagnostics",
                        server_id=self.spec.server_id,
                        diagnostics=list(parsed),
                    )
                return SemanticQueryResult(
                    ok=True,
                    operation="diagnostics",
                    server_id=self.spec.server_id,
                    diagnostics=[],
                )

            all_diags: list[SemanticDiagnostic] = []
            for entries in self._diagnostics_by_uri.values():
                all_diags.extend(entries)
            return SemanticQueryResult(
                ok=True,
                operation="diagnostics",
                server_id=self.spec.server_id,
                diagnostics=all_diags,
            )
        except Exception as exc:
            return SemanticQueryResult(
                ok=False,
                operation="diagnostics",
                server_id=self.spec.server_id,
                error=f"{type(exc).__name__}: {exc}",
            )
