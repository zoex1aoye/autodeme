"""autodeme 只读多语言 LSP 底座（pygls v2 + lsprotocol + 借鉴 MIT solidlsp 启动规范）。"""

from autodeme.semantic.base import ReadOnlyLspClient
from autodeme.semantic.env_detect import detect_project_languages, probe_lsp_environment
from autodeme.semantic.manager import LspClientManager
from autodeme.semantic.providers import build_jdtls_spec, build_vtsls_spec, resolve_server_specs
from autodeme.semantic.spec import (
    LSP_MCP_SERVER_NAME,
    LSP_MCP_TOOL_NAMES,
    LSP_RAW_TOOL_NAMES,
    TOOL_LSP_DEFINITION,
    TOOL_LSP_DIAGNOSTICS,
    TOOL_LSP_FIND_SYMBOL,
    TOOL_LSP_REFERENCES,
    LspConfig,
    LspEnvProbeResult,
    LspServerOverride,
    LspServerSpec,
    LspToolStatus,
    ProjectLspDoctorReport,
    SemanticDiagnostic,
    SemanticLocation,
    SemanticQueryResult,
    SemanticSymbol,
)

__all__ = [
    "LSP_MCP_SERVER_NAME",
    "LSP_MCP_TOOL_NAMES",
    "LSP_RAW_TOOL_NAMES",
    "TOOL_LSP_DEFINITION",
    "TOOL_LSP_DIAGNOSTICS",
    "TOOL_LSP_FIND_SYMBOL",
    "TOOL_LSP_REFERENCES",
    "LspClientManager",
    "LspConfig",
    "LspEnvProbeResult",
    "LspServerOverride",
    "LspServerSpec",
    "LspToolStatus",
    "ProjectLspDoctorReport",
    "ReadOnlyLspClient",
    "SemanticDiagnostic",
    "SemanticLocation",
    "SemanticQueryResult",
    "SemanticSymbol",
    "build_jdtls_spec",
    "build_vtsls_spec",
    "detect_project_languages",
    "probe_lsp_environment",
    "resolve_server_specs",
]
