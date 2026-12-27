"""项目资产解析、内置预设、冻结快照与 Git/非 Git 核验模块。"""

from autodeme.assets.git_verify import GitAssetVerifier
from autodeme.assets.presets import (
    PRESET_AGENTS,
    default_4_stage_template,
    get_preset_agent,
    get_stage_template,
    list_preset_agents,
)
from autodeme.assets.resolver import (
    AssetResolutionError,
    AssetResolver,
    PathBoundaryError,
    compute_git_blob_sha1,
    ensure_within_root,
    freeze_assets_to_dir,
    scan_project_assets,
)

__all__ = [
    "AssetResolutionError",
    "AssetResolver",
    "GitAssetVerifier",
    "PRESET_AGENTS",
    "PathBoundaryError",
    "compute_git_blob_sha1",
    "default_4_stage_template",
    "ensure_within_root",
    "freeze_assets_to_dir",
    "get_preset_agent",
    "get_stage_template",
    "list_preset_agents",
    "scan_project_assets",
]
