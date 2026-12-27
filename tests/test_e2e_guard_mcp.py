"""E2E 安全护栏、敏感认证态拦截与窄 MCP 工具预算测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from autodeme.compiler.compiler import PathGuard
from autodeme.e2e.guard import redact_headers, redact_payload, validate_e2e_url
from autodeme.e2e.loopback import NetworkExposurePolicy
from autodeme.e2e.mcp_tools import build_e2e_tool_handlers
from autodeme.e2e.spec import E2EPolicy, RuntimeLease
from autodeme.models import ProjectConfig
from autodeme.workspace.git_safety import _is_forbidden_staged_path


def test_project_config_backward_compat_with_e2e_defaults() -> None:
    proj = ProjectConfig.model_validate(
        {"project_id": "p1", "name": "legacy", "root_path": "/tmp/legacy"}
    )
    assert proj.network_policy == NetworkExposurePolicy.LOOPBACK_ONLY
    assert proj.runtime_targets == []
    assert proj.auth_profiles == []
    assert proj.e2e_policy.max_browser_steps == 15


def test_validate_e2e_url_origin_and_blocked_auth_routes() -> None:
    ok, _ = validate_e2e_url(
        "http://127.0.0.1:5173/bids",
        allowed_origins=["http://127.0.0.1:5173"],
    )
    assert ok is True

    # 白名单外域名拦截
    ok_ext, msg_ext = validate_e2e_url(
        "https://prod.example.com/bids",
        allowed_origins=["http://127.0.0.1:5173"],
    )
    assert ok_ext is False and "白名单外" in msg_ext

    # 高危认证/权限路由拦截
    for dangerous in ("/logout", "/api/auth/signout", "/user/password", "/admin/roles"):
        ok_d, msg_d = validate_e2e_url(
            f"http://127.0.0.1:5173{dangerous}",
            allowed_origins=["http://127.0.0.1:5173"],
        )
        assert ok_d is False and "高危认证" in msg_d


def test_redact_headers_and_har_payload() -> None:
    headers, hcount = redact_headers(
        {
            "Authorization": "Bearer abcdefghijklmnop",
            "Cookie": "JSESSIONID=secret123",
            "Accept": "application/json",
        }
    )
    assert hcount == 2
    assert headers["Authorization"] == "[REDACTED]"
    assert headers["Cookie"] == "[REDACTED]"
    assert headers["Accept"] == "application/json"

    har = {
        "log": {
            "entries": [
                {
                    "request": {
                        "headers": [
                            {"name": "Authorization", "value": "Bearer supersecret123"},
                            {"name": "Content-Type", "value": "application/json"},
                        ]
                    },
                    "response": {
                        "body": {
                            "access_token": "tok-xyz-123",
                            "note": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456",
                        }
                    },
                }
            ]
        }
    }
    cleaned, count = redact_payload(har)
    assert count >= 3
    req_headers = cleaned["log"]["entries"][0]["request"]["headers"]
    assert req_headers[0]["value"] == "[REDACTED]"
    assert req_headers[1]["value"] == "application/json"
    resp_body = cleaned["log"]["entries"][0]["response"]["body"]
    assert resp_body["access_token"] == "[REDACTED]"
    assert resp_body["note"] == "[REDACTED_JWT]"


def test_path_guard_and_git_safety_block_auth_state_files(tmp_path: Path) -> None:
    guard = PathGuard(tmp_path)
    for sensitive in (
        "playwright/.auth/admin.json",
        "storageState.json",
        "debug.har",
        "cookies.txt",
        "session.cookies",
        ".autodeme/auth/staging.enc",
    ):
        ok_read, _ = guard.check_read(sensitive)
        assert ok_read is False, f"PathGuard should block read: {sensitive}"
        assert _is_forbidden_staged_path(sensitive) is not None, (
            f"git_safety should block: {sensitive}"
        )


async def test_e2e_mcp_tools_enforce_step_budget_and_url_guard(tmp_path: Path) -> None:
    lease = RuntimeLease(
        lease_id="lease-test",
        task_id="task-1",
        target_id="local",
        network_policy=NetworkExposurePolicy.LOOPBACK_ONLY,
        base_url="http://127.0.0.1:15173",
        service_urls={"frontend": "http://127.0.0.1:15173"},
    )
    handlers: dict[str, Any] = {
        h._tool_definition.name: h
        for h in build_e2e_tool_handlers(
            lease=lease,
            workspace_root=tmp_path,
            policy=E2EPolicy(max_browser_steps=1, max_screenshots=0),
        )
    }
    status = json.loads((await handlers["e2e_service_status"]({}))["content"][0]["text"])
    assert status["ok"] is True and status["remaining_steps"] == 1

    # 第一步尝试访问外域 -> 消耗步数且被 URL 白名单拦截
    denied = json.loads(
        (await handlers["e2e_open"]({"url": "https://evil.example.com"}))["content"][0]["text"]
    )
    assert denied["ok"] is False and "白名单外" in denied["error"]

    # 第二步超出 max_browser_steps=1 预算
    over = json.loads(
        (await handlers["e2e_open"]({"url": "http://127.0.0.1:15173/"}))["content"][0]["text"]
    )
    assert over["ok"] is False and "步数上限" in over["error"]

    # 截图上限拦截
    shot = json.loads((await handlers["e2e_screenshot"]({"label": "a"}))["content"][0]["text"])
    assert shot["ok"] is False and "截图上限" in shot["error"]
