"""E2E 运行时测试：并行启动两套前后端、动态端口、SPA 回退与 /api 反代。"""

from __future__ import annotations

import asyncio
import http.client
import json
import sys
from pathlib import Path

import pytest

from autodeme.e2e.loopback import NetworkExposurePolicy
from autodeme.e2e.runtime import RuntimeManager, render_service_template
from autodeme.e2e.spec import (
    HealthCheckSpec,
    RuntimeMode,
    RuntimeTarget,
    ServiceSpec,
)


def _http_get(url: str) -> tuple[int, str]:
    from urllib.parse import urlparse

    p = urlparse(url)
    conn = http.client.HTTPConnection(p.hostname or "127.0.0.1", p.port or 80, timeout=5)
    try:
        conn.request("GET", p.path or "/")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8")
        return resp.status, body
    finally:
        conn.close()


def _create_fake_fullstack(root: Path, label: str) -> None:
    backend = root / "backend"
    backend.mkdir(parents=True, exist_ok=True)
    (backend / "server.py").write_text(
        f"""
import json, os, socketserver
from http.server import BaseHTTPRequestHandler, HTTPServer

host = os.environ.get("SERVER_ADDRESS", "127.0.0.1")
port = int(os.environ["PORT"])

class FastHTTPServer(HTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name = host
        self.server_port = port

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        data = json.dumps({{"stack": "{label}", "path": self.path, "port": port}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

FastHTTPServer((host, port), H).serve_forever()
""".strip(),
        encoding="utf-8",
    )

    dist = root / "frontend" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        f"<!doctype html><html><body>SPA-{label}</body></html>",
        encoding="utf-8",
    )


def test_render_service_template() -> None:
    tpl = "cmd --host={HOST} --port={PORT} --api=${services.backend.url}:${services.backend.port}"
    rendered = render_service_template(
        tpl,
        port=5173,
        host="127.0.0.1",
        service_urls={"backend": "http://127.0.0.1:8081"},
        service_ports={"backend": 8081},
    )
    assert rendered == "cmd --host=127.0.0.1 --port=5173 --api=http://127.0.0.1:8081:8081"


async def test_parallel_two_fullstack_sessions_isolated_and_loopback(tmp_path: Path) -> None:
    ws_a = tmp_path / "session_a"
    ws_b = tmp_path / "session_b"
    _create_fake_fullstack(ws_a, "SESSION-A")
    _create_fake_fullstack(ws_b, "SESSION-B")

    def _make_target(tid: str) -> RuntimeTarget:
        return RuntimeTarget(
            id=tid,
            name=f"测试栈 {tid}",
            mode=RuntimeMode.NATIVE_PROCESS,
            network_policy=NetworkExposurePolicy.LOOPBACK_ONLY,
            reuse_existing_server=False,
            services=[
                ServiceSpec(
                    id="backend",
                    cwd_rel="backend",
                    command=f'"{sys.executable}" server.py',
                    port_env_var="PORT",
                    bind_host_env_var="SERVER_ADDRESS",
                    healthcheck=HealthCheckSpec(target="/health", timeout_s=10.0, interval_s=0.1),
                ),
                ServiceSpec(
                    id="frontend",
                    cwd_rel="frontend",
                    static_dist_dir="dist",
                    proxy_routes={"/api/": "${services.backend.url}"},
                    depends_on=["backend"],
                    healthcheck=HealthCheckSpec(target="/", timeout_s=10.0, interval_s=0.1),
                ),
            ],
        )

    mgr = RuntimeManager(log_dir=tmp_path / "logs")
    lease_a, lease_b = await asyncio.gather(
        mgr.acquire(task_id="task-a", workspace_root=ws_a, target=_make_target("local-a")),
        mgr.acquire(task_id="task-b", workspace_root=ws_b, target=_make_target("local-b")),
    )
    try:
        # 4 个端口完全互不冲突
        ports_a = {s.port for s in lease_a.services}
        ports_b = {s.port for s in lease_b.services}
        assert len(ports_a) == 2 and len(ports_b) == 2
        assert ports_a.isdisjoint(ports_b)

        # SPA history 模式路由回退正确返回各自 index.html
        st_a, html_a = await asyncio.to_thread(_http_get, f"{lease_a.base_url}/bid/detail/123")
        st_b, html_b = await asyncio.to_thread(_http_get, f"{lease_b.base_url}/bid/detail/456")
        assert st_a == 200 and "SPA-SESSION-A" in html_a
        assert st_b == 200 and "SPA-SESSION-B" in html_b

        # /api/ 反代各自精准指向对应会话的后端（零串号、零 CORS）
        api_st_a, api_body_a = await asyncio.to_thread(_http_get, f"{lease_a.base_url}/api/whoami")
        api_st_b, api_body_b = await asyncio.to_thread(_http_get, f"{lease_b.base_url}/api/whoami")
        assert api_st_a == 200 and json.loads(api_body_a)["stack"] == "SESSION-A"
        assert api_st_b == 200 and json.loads(api_body_b)["stack"] == "SESSION-B"
    finally:
        await asyncio.gather(mgr.release(lease_a.lease_id), mgr.release(lease_b.lease_id))


async def test_acquire_rejects_build_failure_loudly(tmp_path: Path) -> None:
    mgr = RuntimeManager(log_dir=tmp_path / "logs")
    target = RuntimeTarget(
        id="bad-build",
        name="编译失败测试",
        services=[
            ServiceSpec(
                id="backend",
                build_command="echo compile error boom >&2 && exit 2",
                command="echo unreachable",
            )
        ],
    )
    with pytest.raises(RuntimeError, match="编译失败"):
        await mgr.acquire(task_id="t-fail", workspace_root=tmp_path, target=target)
