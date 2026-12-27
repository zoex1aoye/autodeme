"""LSP 客户端生命周期管理器：按 (project_id, resolved_workspace_root, server_id) 隔离缓存。"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from autodeme.semantic.base import ReadOnlyLspClient
from autodeme.semantic.env_detect import detect_project_languages, probe_lsp_environment
from autodeme.semantic.providers import resolve_server_specs
from autodeme.semantic.spec import (
    LspConfig,
    LspServerSpec,
    ProjectLspDoctorReport,
    SemanticQueryResult,
)


class LspClientProtocol(Protocol):
    spec: LspServerSpec
    workspace_root: Path

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def find_symbol(
        self, query: str, file_path: str | Path | None = None
    ) -> SemanticQueryResult: ...
    async def definition(
        self, file_path: str | Path, line: int, character: int
    ) -> SemanticQueryResult: ...
    async def references(
        self,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        include_declaration: bool = False,
    ) -> SemanticQueryResult: ...
    async def diagnostics(self, file_path: str | Path | None = None) -> SemanticQueryResult: ...


ClientFactory = Callable[[LspServerSpec, Path, float], LspClientProtocol]
ClientKey = tuple[str, str, str]  # (project_id, resolved_workspace_root, server_id)


def _default_client_factory(
    spec: LspServerSpec,
    workspace_root: Path,
    timeout_seconds: float,
) -> LspClientProtocol:
    return ReadOnlyLspClient(spec, workspace_root, timeout_seconds=timeout_seconds)


class LspClientManager:
    """按项目与 worktree 工作目录懒启动、复用与回收只读 LSP 客户端。"""

    def __init__(
        self,
        *,
        client_factory: ClientFactory | None = None,
        cache_root: Path | None = None,
        max_clients: int = 4,
        idle_ttl_seconds: float = 600.0,
    ) -> None:
        self._client_factory = client_factory or _default_client_factory
        self._cache_root = cache_root
        self._max_clients = max(1, max_clients)
        self._idle_ttl_seconds = idle_ttl_seconds
        self._clients: OrderedDict[ClientKey, tuple[LspClientProtocol, float]] = OrderedDict()
        self._low_priority_keys: set[ClientKey] = set()
        self._lock = asyncio.Lock()

    def apply_budget(
        self,
        *,
        max_clients: int,
        idle_ttl_seconds: float | None = None,
    ) -> None:
        """动态更新全局 LSP 客户端并发上限与空闲回收 TTL。"""
        self._max_clients = max(1, max_clients)
        if idle_ttl_seconds is not None:
            self._idle_ttl_seconds = idle_ttl_seconds

    def status_snapshot(self) -> dict[str, object]:
        """返回当前 LSP 客户端池状态摘要。"""
        return {
            "active_count": len(self._clients),
            "max_clients": self._max_clients,
            "low_priority_count": sum(1 for k in self._clients if k in self._low_priority_keys),
        }

    def active_keys(self) -> list[ClientKey]:
        return list(self._clients.keys())

    def doctor_project(
        self,
        project_root: str | Path,
        config: LspConfig | None = None,
        *,
        languages: list[str] | None = None,
        run_version: bool = True,
    ) -> ProjectLspDoctorReport:
        """只读诊断项目语言栈、本机工具链与可用 LSP Server 列表。"""
        root = Path(project_root).resolve(strict=False)
        cfg = config or LspConfig()
        detected = list(languages) if languages else detect_project_languages(root)
        env = probe_lsp_environment(root, cfg, run_version=run_version)
        specs, warnings = resolve_server_specs(
            root,
            cfg,
            env_probe=env,
            languages=detected,
            cache_root=self._cache_root,
        )
        return ProjectLspDoctorReport(
            project_root=str(root),
            detected_languages=detected,
            env=env,
            available_servers=specs,
            warnings=warnings,
        )

    def _select_spec(
        self,
        specs: list[LspServerSpec],
        file_path: str | Path | None = None,
    ) -> LspServerSpec | None:
        if not specs:
            return None
        if file_path is not None:
            ext = Path(file_path).suffix.lower()
            for spec in specs:
                if ext in spec.file_extensions:
                    return spec
        return specs[0]

    async def evict_idle(self, *, ttl_seconds: float | None = None) -> int:
        """回收空闲超时的 LSP 实例（`await stop()` 在锁外执行，避免阻塞其它项目）。"""
        effective_ttl = self._idle_ttl_seconds if ttl_seconds is None else ttl_seconds
        if effective_ttl <= 0:
            return 0
        now = time.monotonic()
        victims: list[LspClientProtocol] = []
        async with self._lock:
            stale_keys = [
                k
                for k, (_client, last_used) in self._clients.items()
                if now - last_used > effective_ttl
            ]
            for k in stale_keys:
                victim, _ = self._clients.pop(k)
                self._low_priority_keys.discard(k)
                victims.append(victim)
        for victim in victims:
            await victim.stop()
        return len(victims)

    async def get_or_start_client(
        self,
        project_id: str,
        workspace_root: str | Path,
        config: LspConfig,
        *,
        file_path: str | Path | None = None,
        low_priority: bool = False,
    ) -> tuple[LspClientProtocol | None, str | None]:
        """按 (project_id, resolved_workspace_root, server_id) 获取或懒启动 LSP 客户端。"""
        resolved_root = Path(workspace_root).resolve(strict=False)
        specs, warnings = resolve_server_specs(
            resolved_root,
            config,
            cache_root=self._cache_root,
        )
        spec = self._select_spec(specs, file_path=file_path)
        if spec is None:
            reason = "; ".join(warnings) if warnings else "当前工作区未探测到可用的 LSP Server"
            return None, reason

        key: ClientKey = (project_id, str(resolved_root), spec.server_id)
        max_allowed = max(1, min(self._max_clients, config.max_clients))
        ttl = config.idle_ttl_seconds if config.idle_ttl_seconds > 0 else self._idle_ttl_seconds
        now = time.monotonic()
        victims: list[LspClientProtocol] = []
        async with self._lock:
            existing = self._clients.get(key)
            if existing is not None:
                client, _ = existing
                self._clients.move_to_end(key)
                self._clients[key] = (client, now)
                if not low_priority:
                    self._low_priority_keys.discard(key)
                return client, None

            # 启动新实例前先清理空闲超时实例，再优先淘汰低优先级参考仓实例，最后按 LRU 淘汰
            if ttl > 0:
                stale_keys = [
                    k for k, (_c, last_used) in self._clients.items() if now - last_used > ttl
                ]
                for k in stale_keys:
                    victim, _ = self._clients.pop(k)
                    self._low_priority_keys.discard(k)
                    victims.append(victim)
            while len(self._clients) >= max_allowed:
                victim_key = next(
                    (k for k in self._clients if k in self._low_priority_keys),
                    None,
                )
                if victim_key is not None:
                    victim, _last_used = self._clients.pop(victim_key)
                    self._low_priority_keys.discard(victim_key)
                else:
                    old_key, (victim, _last_used) = self._clients.popitem(last=False)
                    self._low_priority_keys.discard(old_key)
                victims.append(victim)

            client = self._client_factory(spec, resolved_root, config.timeout_seconds)
            self._clients[key] = (client, now)
            if low_priority:
                self._low_priority_keys.add(key)
            else:
                self._low_priority_keys.discard(key)

        for victim in victims:
            await victim.stop()
        try:
            await client.start()
        except Exception as exc:
            async with self._lock:
                self._clients.pop(key, None)
                self._low_priority_keys.discard(key)
            return None, f"启动 LSP Server ({spec.server_id}) 失败: {type(exc).__name__}: {exc}"
        return client, None

    async def query_symbol(
        self,
        project_id: str,
        workspace_root: str | Path,
        config: LspConfig,
        query: str,
        file_path: str | Path | None = None,
        *,
        low_priority: bool = False,
    ) -> SemanticQueryResult:
        client, err = await self.get_or_start_client(
            project_id,
            workspace_root,
            config,
            file_path=file_path,
            low_priority=low_priority,
        )
        if client is None:
            return SemanticQueryResult(ok=False, operation="find_symbol", error=err)
        return await client.find_symbol(query, file_path=file_path)

    async def query_definition(
        self,
        project_id: str,
        workspace_root: str | Path,
        config: LspConfig,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        low_priority: bool = False,
    ) -> SemanticQueryResult:
        client, err = await self.get_or_start_client(
            project_id,
            workspace_root,
            config,
            file_path=file_path,
            low_priority=low_priority,
        )
        if client is None:
            return SemanticQueryResult(ok=False, operation="definition", error=err)
        return await client.definition(file_path, line, character)

    async def query_references(
        self,
        project_id: str,
        workspace_root: str | Path,
        config: LspConfig,
        file_path: str | Path,
        line: int,
        character: int,
        *,
        include_declaration: bool = False,
        low_priority: bool = False,
    ) -> SemanticQueryResult:
        client, err = await self.get_or_start_client(
            project_id,
            workspace_root,
            config,
            file_path=file_path,
            low_priority=low_priority,
        )
        if client is None:
            return SemanticQueryResult(ok=False, operation="references", error=err)
        return await client.references(
            file_path,
            line,
            character,
            include_declaration=include_declaration,
        )

    async def query_diagnostics(
        self,
        project_id: str,
        workspace_root: str | Path,
        config: LspConfig,
        file_path: str | Path | None = None,
        *,
        low_priority: bool = False,
    ) -> SemanticQueryResult:
        client, err = await self.get_or_start_client(
            project_id,
            workspace_root,
            config,
            file_path=file_path,
            low_priority=low_priority,
        )
        if client is None:
            return SemanticQueryResult(ok=False, operation="diagnostics", error=err)
        return await client.diagnostics(file_path=file_path)

    async def shutdown_workspace(self, workspace_root: str | Path) -> int:
        """关闭指定工作目录（含某个 worktree）下的所有 LSP 实例。"""
        target = str(Path(workspace_root).resolve(strict=False))
        to_stop: list[LspClientProtocol] = []
        async with self._lock:
            keys = [k for k in self._clients if k[1] == target]
            for k in keys:
                client, _ = self._clients.pop(k)
                self._low_priority_keys.discard(k)
                to_stop.append(client)
        for client in to_stop:
            await client.stop()
        return len(to_stop)

    async def invalidate_workspace(self, workspace_root: str | Path) -> int:
        """重置/硬回退工作区后失效旧 LSP 实例，下次查询会按最新文件重新启动。"""
        return await self.shutdown_workspace(workspace_root)

    async def refresh_client(
        self,
        project_id: str,
        workspace_root: str | Path,
        config: LspConfig,
        *,
        file_path: str | Path | None = None,
        restart: bool = True,
        low_priority: bool = False,
    ) -> dict[str, object]:
        """显式刷新（停止并按需重启）当前工作区的 LSP 实例，清除陈旧索引/诊断缓存。"""
        resolved_root = Path(workspace_root).resolve(strict=False)
        target_server_id: str | None = None
        if file_path is not None:
            specs, _warnings = resolve_server_specs(
                resolved_root,
                config,
                cache_root=self._cache_root,
            )
            spec = self._select_spec(specs, file_path=file_path)
            if spec is not None:
                target_server_id = spec.server_id

        to_stop: list[tuple[ClientKey, LspClientProtocol]] = []
        async with self._lock:
            keys = [
                k
                for k in self._clients
                if k[0] == project_id
                and k[1] == str(resolved_root)
                and (target_server_id is None or k[2] == target_server_id)
            ]
            for k in keys:
                client, _ = self._clients.pop(k)
                self._low_priority_keys.discard(k)
                to_stop.append((k, client))

        for _k, client in to_stop:
            await client.stop()

        stopped_servers = [k[2] for k, _ in to_stop]
        restarted_server: str | None = None
        restart_error: str | None = None
        if restart:
            client, err = await self.get_or_start_client(
                project_id,
                resolved_root,
                config,
                file_path=file_path,
                low_priority=low_priority,
            )
            if client is not None:
                restarted_server = client.spec.server_id
            else:
                restart_error = err

        return {
            "ok": restart_error is None,
            "operation": "refresh",
            "stopped_servers": stopped_servers,
            "restarted_server": restarted_server,
            "error": restart_error,
        }

    async def shutdown_project(self, project_id: str) -> int:
        """关闭某个项目名下（含其全部 worktree）的 LSP 实例。"""
        to_stop: list[LspClientProtocol] = []
        async with self._lock:
            keys = [k for k in self._clients if k[0] == project_id]
            for k in keys:
                client, _ = self._clients.pop(k)
                self._low_priority_keys.discard(k)
                to_stop.append(client)
        for client in to_stop:
            await client.stop()
        return len(to_stop)

    async def aclose(self) -> int:
        """服务退出时释放全部 LSP 子进程。"""
        async with self._lock:
            to_stop = [client for client, _ in self._clients.values()]
            self._clients.clear()
            self._low_priority_keys.clear()
        for client in to_stop:
            await client.stop()
        return len(to_stop)
