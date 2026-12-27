"""只读多语言 LSP 底座的核心配置模型、Server 规范与语义查询结果定义。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

LSP_MCP_SERVER_NAME = "autodeme_lsp"

TOOL_LSP_FIND_SYMBOL = "lsp_find_symbol"
TOOL_LSP_DEFINITION = "lsp_definition"
TOOL_LSP_REFERENCES = "lsp_references"
TOOL_LSP_DIAGNOSTICS = "lsp_diagnostics"
TOOL_LSP_REFRESH = "lsp_refresh"

LSP_RAW_TOOL_NAMES: tuple[str, ...] = (
    TOOL_LSP_FIND_SYMBOL,
    TOOL_LSP_DEFINITION,
    TOOL_LSP_REFERENCES,
    TOOL_LSP_DIAGNOSTICS,
    TOOL_LSP_REFRESH,
)

LSP_MCP_TOOL_NAMES: list[str] = [
    f"mcp__{LSP_MCP_SERVER_NAME}__{name}" for name in LSP_RAW_TOOL_NAMES
]


class LspServerOverride(BaseModel):
    """项目级单个 LSP Server 启动覆盖配置。"""

    enabled: bool = True
    command: str | None = None
    args: list[str] | None = None
    extra_args: list[str] = Field(default_factory=list)
    env_overrides: dict[str, str] = Field(default_factory=dict)
    initialization_options: dict[str, Any] = Field(default_factory=dict)


class LspConfig(BaseModel):
    """项目级只读 LSP 配置（挂载于 ProjectConfig.lsp，默认关闭以兼容旧项目）。"""

    enabled: bool = False
    auto_detect: bool = True
    jdtls_home: str | None = None
    java_home: str | None = None
    maven_home: str | None = None
    gradle_home: str | None = None
    node_path: str | None = None
    vtsls_path: str | None = None
    cache_dir: str | None = None
    timeout_seconds: float = 15.0
    max_clients: int = 4
    idle_ttl_seconds: float = 600.0
    jdtls_xmx: str = "2G"
    java_runtimes: list[dict[str, Any]] = Field(default_factory=list)
    maven_user_settings: str | None = None
    maven_global_settings: str | None = None
    maven_local_repo: str | None = None
    servers: dict[str, LspServerOverride] = Field(default_factory=dict)
    env_overrides: dict[str, str] = Field(default_factory=dict)


class MavenRepoResolution(BaseModel):
    """自适应解析出的 Maven 本地仓库路径及可解释诊断元数据。"""

    path: str
    source: str
    exists: bool = False
    settings_file: str | None = None
    candidates: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class LspServerSpec(BaseModel):
    """单个语言服务器的完整可执行启动规范。"""

    server_id: str
    languages: list[str] = Field(default_factory=list)
    file_extensions: list[str] = Field(default_factory=list)
    marker_files: list[str] = Field(default_factory=list)
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    initialization_options: dict[str, Any] = Field(default_factory=dict)
    workspace_data_dir: str | None = None


class SemanticLocation(BaseModel):
    """只读语义跳转/引用位置（0-indexed 行列号转为 1-indexed 便于模型阅读）。"""

    file_path: str
    line: int
    character: int
    end_line: int | None = None
    end_character: int | None = None


class SemanticSymbol(BaseModel):
    """工作区或文件内的符号条目。"""

    name: str
    kind: str
    container_name: str | None = None
    location: SemanticLocation


class SemanticDiagnostic(BaseModel):
    """语言服务器发布的诊断条目。"""

    file_path: str
    severity: str
    message: str
    line: int
    character: int
    source: str | None = None
    code: str | None = None


class SemanticQueryResult(BaseModel):
    """统一只读语义查询回执：失败或超时不静默吞错。"""

    ok: bool = True
    operation: str
    server_id: str | None = None
    locations: list[SemanticLocation] = Field(default_factory=list)
    symbols: list[SemanticSymbol] = Field(default_factory=list)
    diagnostics: list[SemanticDiagnostic] = Field(default_factory=list)
    filtered_out_of_bounds: int = 0
    truncated: bool = False
    error: str | None = None


class LspToolStatus(BaseModel):
    """单项运行环境/工具探测状态。"""

    name: str
    found: bool
    path: str | None = None
    version: str | None = None
    source: str | None = None
    detail: str | None = None


class LspEnvProbeResult(BaseModel):
    """本机与项目相关工具链的只读探测结果。"""

    java: LspToolStatus
    mvn: LspToolStatus
    gradle: LspToolStatus
    lombok: LspToolStatus
    jdtls: LspToolStatus
    node: LspToolStatus
    vtsls: LspToolStatus


class ProjectLspDoctorReport(BaseModel):
    """`autodeme lsp-doctor` 只读诊断报告。"""

    project_root: str
    detected_languages: list[str] = Field(default_factory=list)
    env: LspEnvProbeResult
    available_servers: list[LspServerSpec] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def default_lsp_cache_dir(config: LspConfig | None = None) -> Path:
    """解析 LSP 工作区缓存目录（默认 `~/.cache/autodeme/lsp`）。"""
    if config and config.cache_dir:
        return Path(config.cache_dir).expanduser().resolve(strict=False)
    return (Path.home() / ".cache" / "autodeme" / "lsp").resolve(strict=False)
