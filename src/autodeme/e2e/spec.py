"""E2E 端到端验收核心模型：RuntimeTarget、ServiceSpec、AuthProfile 与 E2EPolicy。"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field

from autodeme.e2e.loopback import DEFAULT_LOOPBACK_HOST, NetworkExposurePolicy

E2E_MCP_SERVER_NAME = "autodeme_e2e"

TOOL_E2E_SERVICE_STATUS = "e2e_service_status"
TOOL_E2E_OPEN = "e2e_open"
TOOL_E2E_SNAPSHOT = "e2e_snapshot"
TOOL_E2E_CLICK = "e2e_click"
TOOL_E2E_FILL = "e2e_fill"
TOOL_E2E_SCREENSHOT = "e2e_screenshot"
TOOL_E2E_RUN_HURL = "e2e_run_hurl"

E2E_RAW_TOOL_NAMES: tuple[str, ...] = (
    TOOL_E2E_SERVICE_STATUS,
    TOOL_E2E_OPEN,
    TOOL_E2E_SNAPSHOT,
    TOOL_E2E_CLICK,
    TOOL_E2E_FILL,
    TOOL_E2E_SCREENSHOT,
    TOOL_E2E_RUN_HURL,
)
E2E_MCP_TOOLS: list[str] = [f"mcp__{E2E_MCP_SERVER_NAME}__{name}" for name in E2E_RAW_TOOL_NAMES]


class RuntimeMode(StrEnum):
    """E2E 被测服务运行方式。"""

    REMOTE_URL = "remote_url"  # 直连已部署测试/预发环境（零本地启动）
    NATIVE_PROCESS = "native_process"  # 本机轻量原生进程（build-once + 限堆/静态托管）
    DOCKER_COMPOSE = "docker_compose"  # 按需容器（强制 -p 隔离 + 限额）


class HealthCheckSpec(BaseModel):
    """服务就绪探测规范。"""

    kind: Literal["http_get", "tcp", "log_regex"] = "http_get"
    target: str = "/"
    expected_status: int = 200
    timeout_s: float = 60.0
    interval_s: float = 0.5


class ServiceSpec(BaseModel):
    """单个可启动服务配置（语言/框架无关）。"""

    id: str
    mode: RuntimeMode = RuntimeMode.NATIVE_PROCESS
    cwd_rel: str = "."
    build_command: str | None = None
    build_env: dict[str, str] = Field(default_factory=dict)
    command: str | None = None
    static_dist_dir: str | None = None  # 若指定，则自动用轻量 SPA + 反代托管
    proxy_routes: dict[str, str] = Field(
        default_factory=dict
    )  # 如 {"/api/": "${services.backend.url}"}
    compose_file: str | None = None
    compose_service: str | None = None
    depends_on: list[str] = Field(default_factory=list)
    port_env_var: str | None = "PORT"
    bind_host_env_var: str | None = None
    internal_port: int | None = None
    bind_host: str = DEFAULT_LOOPBACK_HOST
    env: dict[str, str] = Field(default_factory=dict)
    healthcheck: HealthCheckSpec | None = Field(default_factory=HealthCheckSpec)
    shared_across_worktrees: bool = False


class AuthProfile(BaseModel):
    """E2E 认证配置（严禁存放明文密码/Token/Cookie，仅存 secret_ref）。"""

    profile_id: str
    label: str
    mode: Literal["storage_state", "api_secret", "seeded_test_account"] = "storage_state"
    allowed_origins: list[str] = Field(default_factory=list)
    validate_url: str | None = None
    secret_ref: str
    auth_setup_command: str | None = None


class E2EPolicy(BaseModel):
    """E2E 执行护栏与上下文预算。"""

    max_browser_steps: int = 15
    max_screenshots: int = 2
    max_snapshot_chars: int = 6000
    blocked_auth_paths: list[str] = Field(
        default_factory=lambda: [
            "/logout",
            "/signout",
            "/password",
            "/reset-password",
            "/mfa",
            "/roles",
            "/permissions",
            "/oauth/revoke",
        ]
    )


class RuntimeTarget(BaseModel):
    """统一运行目标：供「独立 E2E 会话」与「Stage 4 E2E 节点」共用。"""

    id: str
    name: str
    mode: RuntimeMode = RuntimeMode.NATIVE_PROCESS
    network_policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY
    base_url: str | None = None  # mode=remote_url 时直连目标 URL
    allowed_origins: list[str] = Field(default_factory=list)
    reuse_existing_server: bool = False  # 并行 worktree 默认 False，严防误测旧分支代码
    services: list[ServiceSpec] = Field(default_factory=list)
    auth_profile_id: str | None = None
    policy: E2EPolicy = Field(default_factory=E2EPolicy)


class ServiceLeaseInfo(BaseModel):
    """单个受管服务的运行时非敏感租约信息。"""

    id: str
    mode: RuntimeMode
    host: str
    port: int | None = None
    url: str
    pid: int | None = None
    healthy: bool = False
    log_path: str | None = None


class RuntimeLease(BaseModel):
    """一次 E2E 验收持有的运行时租约（小回执，无原始日志/无凭证）。"""

    lease_id: str
    task_id: str
    target_id: str
    network_policy: NetworkExposurePolicy
    base_url: str
    service_urls: dict[str, str] = Field(default_factory=dict)
    services: list[ServiceLeaseInfo] = Field(default_factory=list)
    temp_dir: str | None = None
