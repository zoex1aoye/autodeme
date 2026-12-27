"""E2E 运行时管理器：Build-Once、动态端口、SPA 反代、Loopback Gate 与回收。"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import http.client
import json
import mimetypes
import os
import re
import signal
import socket
import socketserver
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from autodeme.e2e.guard import extract_origin
from autodeme.e2e.loopback import (
    DEFAULT_LOOPBACK_HOST,
    NetworkExposurePolicy,
    audit_command_exposure,
    audit_docker_compose_ports,
    validate_bind_host,
    verify_ports_loopback_only,
)
from autodeme.e2e.spec import (
    HealthCheckSpec,
    RuntimeLease,
    RuntimeMode,
    RuntimeTarget,
    ServiceLeaseInfo,
    ServiceSpec,
)
from autodeme.workspace.git_safety import run_command_in_process_group


def allocate_free_port(host: str = DEFAULT_LOOPBACK_HOST) -> int:
    """向操作系统申请一个当前空闲的 TCP 端口（配合启动重试避免 TOCTOU 竞态）。"""
    bind_addr = "127.0.0.1" if host.lower() == "localhost" else host
    family = socket.AF_INET6 if ":" in bind_addr else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((bind_addr, 0))
        return int(sock.getsockname()[1])


def render_service_template(
    template: str,
    *,
    port: int | None,
    host: str,
    service_urls: dict[str, str],
    service_ports: dict[str, int],
) -> str:
    """渲染命令/环境变量模板中的 `{PORT}`、`{HOST}` 与 `${services.<id>.url|port}`。"""
    out = template
    if port is not None:
        out = out.replace("{PORT}", str(port)).replace("${PORT}", str(port))
    out = out.replace("{HOST}", host).replace("${HOST}", host)

    def _replace_svc(match: re.Match[str]) -> str:
        svc_id, field = match.group(1), match.group(2)
        if field == "url":
            return service_urls.get(svc_id, match.group(0))
        if field == "port" and svc_id in service_ports:
            return str(service_ports[svc_id])
        return match.group(0)

    return re.sub(r"\$\{services\.([a-zA-Z0-9_-]+)\.(url|port)\}", _replace_svc, out)


def _create_spa_proxy_server(
    dist_dir: Path,
    *,
    host: str,
    port: int,
    proxy_routes: dict[str, str],
) -> ThreadingHTTPServer:
    """零依赖轻量 SPA 静态托管 + 动态路径反向代理服务器（~15MB 内存，支持 history 路由回退）。"""
    root = dist_dir.resolve()
    normalized_routes = sorted(
        [(prefix, target.rstrip("/")) for prefix, target in proxy_routes.items()],
        key=lambda item: len(item[0]),
        reverse=True,
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:  # noqa: A002
            return  # 静音 stdout，避免污染控制台

        def _match_proxy(self) -> tuple[str, str] | None:
            for prefix, target in normalized_routes:
                if self.path.startswith(prefix):
                    return prefix, target
            return None

        def _proxy_request(self, matched_prefix: str, target_base: str) -> None:
            parsed = urlparse(target_base)
            conn_cls = (
                http.client.HTTPSConnection
                if parsed.scheme == "https"
                else http.client.HTTPConnection
            )
            upstream_host = parsed.hostname or "127.0.0.1"
            upstream_port = parsed.port or (443 if parsed.scheme == "https" else 80)
            target_path_prefix = parsed.path.rstrip("/")
            if target_path_prefix:
                rel_suffix = self.path[len(matched_prefix.rstrip("/")) :]
                upstream_path = f"{target_path_prefix}{rel_suffix}"
            else:
                upstream_path = self.path
            content_len = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(content_len) if content_len > 0 else None
            headers = {
                k: v
                for k, v in self.headers.items()
                if k.lower() not in {"host", "connection", "transfer-encoding"}
            }
            headers["Host"] = parsed.netloc
            conn = conn_cls(upstream_host, upstream_port, timeout=30)
            try:
                conn.request(self.command, upstream_path, body=body, headers=headers)
                resp = conn.getresponse()
                data = resp.read()
                self.send_response(resp.status, resp.reason)
                for hk, hv in resp.getheaders():
                    if hk.lower() not in {"transfer-encoding", "connection"}:
                        self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(data)
            except OSError as exc:
                payload = json.dumps({"error": f"upstream unreachable: {exc}"}).encode("utf-8")
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            finally:
                conn.close()

        def _serve_static(self) -> None:
            rel = urlparse(self.path).path.lstrip("/")
            candidate = (root / rel).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                self.send_error(403, "Forbidden")
                return
            if not rel or not candidate.is_file():
                candidate = root / "index.html"
            if not candidate.is_file():
                self.send_error(404, "index.html not found")
                return
            data = candidate.read_bytes()
            ctype, _ = mimetypes.guess_type(str(candidate))
            self.send_response(200)
            self.send_header("Content-Type", ctype or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            matched = self._match_proxy()
            if matched:
                self._proxy_request(matched[0], matched[1])
            else:
                self._serve_static()

        def do_HEAD(self) -> None:  # noqa: N802
            self.do_GET()

        def do_POST(self) -> None:  # noqa: N802
            matched = self._match_proxy()
            if matched:
                self._proxy_request(matched[0], matched[1])
            else:
                self.send_error(405, "Method Not Allowed")

        def do_PUT(self) -> None:  # noqa: N802
            self.do_POST()

        def do_PATCH(self) -> None:  # noqa: N802
            self.do_POST()

        def do_DELETE(self) -> None:  # noqa: N802
            self.do_POST()

        def do_OPTIONS(self) -> None:  # noqa: N802
            matched = self._match_proxy()
            if matched:
                self._proxy_request(matched[0], matched[1])
            else:
                self.send_response(204)
                self.end_headers()

    class _FastThreadingHTTPServer(ThreadingHTTPServer):
        """跳过 HTTPServer.server_bind 默认的 socket.getfqdn()，避免内网/VPN 下反向 DNS 卡死。"""

        allow_reuse_address = True

        def server_bind(self) -> None:
            socketserver.TCPServer.server_bind(self)
            addr, bound_port = self.server_address[:2]
            self.server_name = str(addr)
            self.server_port = int(bound_port)

    return _FastThreadingHTTPServer((host, port), _Handler)


async def _wait_http_health(
    base_url: str,
    spec: HealthCheckSpec,
) -> tuple[bool, str]:
    target_url = (
        spec.target
        if spec.target.startswith(("http://", "https://"))
        else f"{base_url.rstrip('/')}/{spec.target.lstrip('/')}"
    )
    parsed = urlparse(target_url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    def _probe_once() -> tuple[bool, str]:
        if spec.kind == "tcp":
            try:
                with socket.create_connection((host, port), timeout=2.0):
                    return True, "tcp ok"
            except OSError as exc:
                return False, str(exc)
        conn_cls = (
            http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        )
        conn = conn_cls(host, port, timeout=3.0)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            resp.read()
            ok = resp.status == spec.expected_status or (
                spec.expected_status == 200 and 200 <= resp.status < 400
            )
            return ok, f"HTTP {resp.status}"
        except OSError as exc:
            return False, str(exc)
        finally:
            conn.close()

    deadline = asyncio.get_running_loop().time() + spec.timeout_s
    last_err = ""
    while asyncio.get_running_loop().time() < deadline:
        ok, detail = await asyncio.to_thread(_probe_once)
        if ok:
            return True, detail
        last_err = detail
        await asyncio.sleep(spec.interval_s)
    return False, f"健康检查超时 ({spec.timeout_s}s): {last_err}"


class _ActiveHandle:
    def __init__(self) -> None:
        self.procs: list[asyncio.subprocess.Process] = []
        self.threads: list[tuple[ThreadingHTTPServer, threading.Thread]] = []
        self.compose_projects: list[tuple[str, Path, Path]] = []
        self.log_files: list[Any] = []


class RuntimeManager:
    """统一管理 remote_url / native_process / docker_compose 运行时租约与回收。"""

    def __init__(self, *, log_dir: Path | None = None) -> None:
        self.log_dir = log_dir
        self._handles: dict[str, _ActiveHandle] = {}

    async def acquire(
        self,
        *,
        task_id: str,
        workspace_root: Path,
        target: RuntimeTarget,
        extra_env: dict[str, str] | None = None,
        run_loopback_gate: bool = True,
    ) -> RuntimeLease:
        """启动并校验目标运行时，返回非敏感 RuntimeLease（失败不静默，自动回收已启进程）。"""
        lease_id = f"lease-{uuid.uuid4().hex[:8]}"
        handle = _ActiveHandle()
        self._handles[lease_id] = handle
        root = Path(workspace_root).resolve(strict=True)
        logs_root = self.log_dir or (root / ".autodeme" / "e2e_logs")
        logs_root.mkdir(parents=True, exist_ok=True)

        policy = target.network_policy
        service_urls: dict[str, str] = {}
        service_ports: dict[str, int] = {}
        service_infos: list[ServiceLeaseInfo] = []

        try:
            # 1. 直连远端/测试环境：免启停，仅做健康检查
            if target.mode == RuntimeMode.REMOTE_URL:
                if not target.base_url:
                    raise ValueError(f"RuntimeTarget {target.id} 为 remote_url 模式但缺少 base_url")
                origin = extract_origin(target.base_url)
                if origin is None:
                    raise ValueError(f"非法 remote_url: {target.base_url!r}")
                hc = target.services[0].healthcheck if target.services else HealthCheckSpec()
                if hc is not None:
                    ok, detail = await _wait_http_health(target.base_url, hc)
                    if not ok:
                        raise RuntimeError(f"远端测试环境健康探测失败: {detail}")
                return RuntimeLease(
                    lease_id=lease_id,
                    task_id=task_id,
                    target_id=target.id,
                    network_policy=policy,
                    base_url=target.base_url.rstrip("/"),
                    service_urls={"main": target.base_url.rstrip("/")},
                    services=[
                        ServiceLeaseInfo(
                            id="main",
                            mode=RuntimeMode.REMOTE_URL,
                            host=urlparse(target.base_url).hostname or "",
                            port=urlparse(target.base_url).port,
                            url=target.base_url.rstrip("/"),
                            healthy=True,
                        )
                    ],
                )

            # 2. 本机受管服务启动（按声明顺序启动，支持前置 build_command）
            for svc in target.services:
                bind_host = validate_bind_host(svc.bind_host, policy=policy)
                svc_cwd = (root / svc.cwd_rel).resolve()

                if svc.mode == RuntimeMode.DOCKER_COMPOSE:
                    await self._start_compose_service(
                        svc=svc,
                        svc_cwd=svc_cwd,
                        task_id=task_id,
                        policy=policy,
                        handle=handle,
                        service_urls=service_urls,
                        service_ports=service_ports,
                        service_infos=service_infos,
                        logs_root=logs_root,
                    )
                    continue

                # Build-Once（仅 native_process）
                if svc.build_command:
                    build_log = logs_root / f"{lease_id}_{svc.id}_build.log"
                    b_env = dict(os.environ)
                    if extra_env:
                        b_env.update(extra_env)
                    b_env.update(
                        {
                            k: render_service_template(
                                v,
                                port=None,
                                host=bind_host,
                                service_urls=service_urls,
                                service_ports=service_ports,
                            )
                            for k, v in svc.build_env.items()
                        }
                    )
                    rc, out, err = await run_command_in_process_group(
                        ["sh", "-c", svc.build_command],
                        cwd=svc_cwd,
                        env=b_env,
                        timeout_s=300.0,
                    )
                    build_log.write_text(f"{out}\n{err}", encoding="utf-8")
                    if rc != 0:
                        tail = (err or out).strip()[-300:]
                        raise RuntimeError(
                            f"服务 `{svc.id}` 编译失败 (exit={rc})：{tail}（日志: {build_log}）"
                        )

                port = allocate_free_port(bind_host)
                url = f"http://{bind_host}:{port}"
                svc_log_path = logs_root / f"{lease_id}_{svc.id}.log"

                if svc.static_dist_dir:
                    dist_path = (svc_cwd / svc.static_dist_dir).resolve()
                    if not dist_path.is_dir():
                        raise FileNotFoundError(
                            f"前端静态产物目录不存在: {dist_path}（请先配置或执行 build_command）"
                        )
                    rendered_routes = {
                        prefix: render_service_template(
                            target_tpl,
                            port=port,
                            host=bind_host,
                            service_urls=service_urls,
                            service_ports=service_ports,
                        )
                        for prefix, target_tpl in svc.proxy_routes.items()
                    }
                    server = _create_spa_proxy_server(
                        dist_path,
                        host=bind_host,
                        port=port,
                        proxy_routes=rendered_routes,
                    )
                    thread = threading.Thread(
                        target=functools.partial(server.serve_forever, poll_interval=0.2),
                        daemon=True,
                    )
                    thread.start()
                    handle.threads.append((server, thread))
                    pid: int | None = os.getpid()
                else:
                    if not svc.command:
                        raise ValueError(f"服务 `{svc.id}` 缺少 command 或 static_dist_dir")
                    rendered_cmd = render_service_template(
                        svc.command,
                        port=port,
                        host=bind_host,
                        service_urls=service_urls,
                        service_ports=service_ports,
                    )
                    ok_cmd, cmd_issues = audit_command_exposure(rendered_cmd, policy=policy)
                    if not ok_cmd:
                        raise RuntimeError(
                            f"服务 `{svc.id}` 启动命令违反网络策略 {policy.value}: "
                            + "; ".join(cmd_issues)
                        )
                    proc_env = dict(os.environ)
                    # 剥离宿主/CLI 注入的端口变量，避免 Spring Boot 宽松绑定劫持动态端口
                    proc_env.pop("SERVER__PORT", None)
                    proc_env.pop("SERVER_PORT", None)
                    if extra_env:
                        proc_env.update(extra_env)
                    if svc.port_env_var:
                        proc_env[svc.port_env_var] = str(port)
                    if svc.bind_host_env_var:
                        proc_env[svc.bind_host_env_var] = bind_host
                    # 自动收紧常见框架回环变量（loopback_only 下防 Spring/Management 默认全网卡）
                    if policy == NetworkExposurePolicy.LOOPBACK_ONLY:
                        proc_env.setdefault("SERVER_ADDRESS", bind_host)
                        proc_env.setdefault("MANAGEMENT_SERVER_ADDRESS", bind_host)
                    for k, v in svc.env.items():
                        proc_env[k] = render_service_template(
                            v,
                            port=port,
                            host=bind_host,
                            service_urls=service_urls,
                            service_ports=service_ports,
                        )

                    log_fh = svc_log_path.open("w", encoding="utf-8")
                    handle.log_files.append(log_fh)
                    proc = await asyncio.create_subprocess_shell(
                        rendered_cmd,
                        cwd=str(svc_cwd),
                        env=proc_env,
                        stdout=log_fh,
                        stderr=asyncio.subprocess.STDOUT,
                        start_new_session=(os.name == "posix"),
                    )
                    handle.procs.append(proc)
                    pid = proc.pid

                # 健康检查
                if svc.healthcheck is not None:
                    ok_hc, hc_detail = await _wait_http_health(url, svc.healthcheck)
                    if not ok_hc:
                        raise RuntimeError(f"服务 `{svc.id}` 启动后未就绪: {hc_detail}")

                service_urls[svc.id] = url
                service_ports[svc.id] = port
                service_infos.append(
                    ServiceLeaseInfo(
                        id=svc.id,
                        mode=svc.mode,
                        host=bind_host,
                        port=port,
                        url=url,
                        pid=pid,
                        healthy=True,
                        log_path=str(svc_log_path),
                    )
                )

            # 3. 启动后确定性 Loopback Gate（拦截 Colima/框架忽略环境变量导致的局域网暴露）
            if run_loopback_gate and policy == NetworkExposurePolicy.LOOPBACK_ONLY:
                ports_to_check = {p for p in service_ports.values() if p is not None}
                ok_lb, violations = verify_ports_loopback_only(ports_to_check, policy=policy)
                if not ok_lb:
                    raise RuntimeError("Loopback Gate 安全闸门未通过: " + "; ".join(violations))

            base_url = target.base_url or (
                service_infos[-1].url if service_infos else "http://127.0.0.1"
            )
            return RuntimeLease(
                lease_id=lease_id,
                task_id=task_id,
                target_id=target.id,
                network_policy=policy,
                base_url=base_url.rstrip("/"),
                service_urls=service_urls,
                services=service_infos,
            )
        except Exception:
            await self.release(lease_id)
            raise

    async def _start_compose_service(
        self,
        *,
        svc: ServiceSpec,
        svc_cwd: Path,
        task_id: str,
        policy: NetworkExposurePolicy,
        handle: _ActiveHandle,
        service_urls: dict[str, str],
        service_ports: dict[str, int],
        service_infos: list[ServiceLeaseInfo],
        logs_root: Path,
    ) -> None:
        if not svc.compose_file or not svc.compose_service:
            raise ValueError(f"docker_compose 服务 `{svc.id}` 缺少 compose_file 或 compose_service")
        compose_path = (svc_cwd / svc.compose_file).resolve()
        proj_name = f"autodeme-{task_id}-{svc.id}"

        rc, out, err = await run_command_in_process_group(
            [
                "docker",
                "compose",
                "-p",
                proj_name,
                "-f",
                str(compose_path),
                "config",
                "--format",
                "json",
            ],
            cwd=svc_cwd,
            timeout_s=30.0,
        )
        if rc != 0:
            raise RuntimeError(f"docker compose config 校验失败: {(err or out).strip()[:300]}")
        cfg_json = json.loads(out)
        ok_ports, issues = audit_docker_compose_ports(cfg_json, policy=policy)
        if not ok_ports:
            raise RuntimeError("docker compose 端口审计未通过: " + "; ".join(issues))

        rc_up, out_up, err_up = await run_command_in_process_group(
            [
                "docker",
                "compose",
                "-p",
                proj_name,
                "-f",
                str(compose_path),
                "up",
                "-d",
                svc.compose_service,
            ],
            cwd=svc_cwd,
            timeout_s=120.0,
        )
        log_path = logs_root / f"{proj_name}.log"
        log_path.write_text(f"{out_up}\n{err_up}", encoding="utf-8")
        if rc_up != 0:
            raise RuntimeError(f"docker compose up 失败: {(err_up or out_up).strip()[:300]}")
        handle.compose_projects.append((proj_name, compose_path, svc_cwd))

        if svc.internal_port is None:
            return
        rc_p, out_p, _ = await run_command_in_process_group(
            [
                "docker",
                "compose",
                "-p",
                proj_name,
                "-f",
                str(compose_path),
                "port",
                svc.compose_service,
                str(svc.internal_port),
            ],
            cwd=svc_cwd,
            timeout_s=15.0,
        )
        if rc_p == 0 and ":" in out_p.strip():
            mapped = out_p.strip().splitlines()[0]
            host_part, port_str = mapped.rsplit(":", 1)
            port = int(port_str)
            url = f"http://{host_part}:{port}"
            service_urls[svc.id] = url
            service_ports[svc.id] = port
            service_infos.append(
                ServiceLeaseInfo(
                    id=svc.id,
                    mode=RuntimeMode.DOCKER_COMPOSE,
                    host=host_part,
                    port=port,
                    url=url,
                    healthy=True,
                    log_path=str(log_path),
                )
            )

    async def release(self, lease_id: str) -> None:
        """优雅回收指定租约对应的全部子进程组、SPA 反代线程与 Compose 容器。"""
        handle = self._handles.pop(lease_id, None)
        if handle is None:
            return

        for server, thread in reversed(handle.threads):
            with contextlib.suppress(Exception):
                server.shutdown()
                server.server_close()
            thread.join(timeout=2.0)

        for proc in reversed(handle.procs):
            if proc.returncode is not None:
                continue
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError, OSError):
                        proc.kill()

        for proj_name, compose_path, cwd in reversed(handle.compose_projects):
            with contextlib.suppress(Exception):
                await run_command_in_process_group(
                    ["docker", "compose", "-p", proj_name, "-f", str(compose_path), "down", "-v"],
                    cwd=cwd,
                    timeout_s=30.0,
                )

        for fh in handle.log_files:
            with contextlib.suppress(Exception):
                fh.close()

    async def release_all(self) -> None:
        """优雅回收当前 RuntimeManager 持有的全部活跃租约。"""
        for lease_id in list(self._handles.keys()):
            await self.release(lease_id)
