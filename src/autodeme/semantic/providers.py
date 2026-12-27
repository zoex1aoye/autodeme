"""内置语言 Provider 启动规范（借鉴 MIT oraios/serena/src/solidlsp 参数设计，不含 GPL 代码）。"""

from __future__ import annotations

import hashlib
import os
import platform
from pathlib import Path

from autodeme.semantic.env_detect import detect_project_languages, probe_lsp_environment
from autodeme.semantic.spec import (
    LspConfig,
    LspEnvProbeResult,
    LspServerOverride,
    LspServerSpec,
    default_lsp_cache_dir,
)


def _workspace_hash(workspace_root: Path) -> str:
    return hashlib.sha1(str(workspace_root.resolve(strict=False)).encode("utf-8")).hexdigest()[:12]


def _jdtls_config_dir(jdtls_home: Path) -> Path | None:
    system = platform.system().lower()
    if "darwin" in system:
        candidate = (
            jdtls_home / "config_mac_arm"
            if platform.machine() == "arm64"
            else jdtls_home / "config_mac"
        )
        if candidate.is_dir():
            return candidate
        fallback = jdtls_home / "config_mac"
        if fallback.is_dir():
            return fallback
    elif "windows" in system:
        candidate = jdtls_home / "config_win"
        if candidate.is_dir():
            return candidate
    else:
        candidate = jdtls_home / "config_linux"
        if candidate.is_dir():
            return candidate
    return None


def _build_subprocess_env(
    env_probe: LspEnvProbeResult,
    config: LspConfig,
    override: LspServerOverride | None = None,
) -> dict[str, str]:
    """为 LSP 子进程构造独立环境变量，避免污染 agent 的 clean_env。"""
    env: dict[str, str] = {}
    if "PATH" in os.environ:
        env["PATH"] = os.environ["PATH"]
    if env_probe.java.found and env_probe.java.path:
        java_home_path = Path(env_probe.java.path).resolve(strict=False).parent.parent
        # 跳过 jenv/asdf 等 shim 目录（没有真实 lib/ 或 bin/javac），避免污染子进程 JAVA_HOME
        if (java_home_path / "lib").is_dir() or (java_home_path / "bin" / "javac").is_file():
            env["JAVA_HOME"] = str(java_home_path)
    if config.maven_home:
        env["MAVEN_HOME"] = str(Path(config.maven_home).expanduser())
    if config.gradle_home:
        env["GRADLE_HOME"] = str(Path(config.gradle_home).expanduser())
    env.update(config.env_overrides)
    if override:
        env.update(override.env_overrides)
    return env


def _deep_merge(base: dict, override: dict) -> dict:
    """递归合并字典，避免用户自定义 initialization_options 冲掉默认 settings。"""
    merged = dict(base)
    for k, v in override.items():
        if isinstance(merged.get(k), dict) and isinstance(v, dict):
            merged[k] = _deep_merge(merged[k], v)
        else:
            merged[k] = v
    return merged


def build_jdtls_spec(
    workspace_root: Path,
    config: LspConfig,
    env_probe: LspEnvProbeResult,
    *,
    cache_root: Path | None = None,
    override: LspServerOverride | None = None,
) -> tuple[LspServerSpec | None, list[str]]:
    """构造 Eclipse jdt.ls 启动规范（级联只读配置 + Lombok + 独立 `-data`）。"""
    warnings: list[str] = []
    if not env_probe.jdtls.found or not env_probe.jdtls.path:
        warnings.append(env_probe.jdtls.detail or "未检测到 jdt.ls")
        return None, warnings
    if not env_probe.java.found or not env_probe.java.path:
        warnings.append(env_probe.java.detail or "未检测到 JDK（jdt.ls 需 JDK 21+）")
        return None, warnings

    cache_base = cache_root or default_lsp_cache_dir(config)
    ws_hash = _workspace_hash(workspace_root)
    data_dir = cache_base / "jdtls-data" / ws_hash
    cfg_area_dir = cache_base / "jdtls-config" / ws_hash
    entry = Path(env_probe.jdtls.path)
    is_jar = env_probe.jdtls.detail == "launcher_jar" or entry.suffix == ".jar"

    env = _build_subprocess_env(env_probe, config, override)
    if override and override.command:
        command = override.command
        args = list(override.args or [])
    elif is_jar:
        command = env_probe.java.path
        args = [
            "-Declipse.application=org.eclipse.jdt.ls.core.id1",
            "-Dosgi.bundles.defaultStartLevel=4",
            "-Declipse.product=org.eclipse.jdt.ls.core.product",
            "-Dlog.level=ERROR",
            f"-Xmx{config.jdtls_xmx}",
            "-Dsun.zip.disableMemoryMapping=true",
        ]
        if config.maven_local_repo:
            m2_abs = Path(config.maven_local_repo).expanduser().resolve(strict=False)
            args.append(f"-Dmaven.repo.local={m2_abs}")
        if env_probe.lombok.found and env_probe.lombok.path:
            args.append(f"-javaagent:{env_probe.lombok.path}")
        jdtls_home = entry.parent.parent
        base_cfg_dir = _jdtls_config_dir(jdtls_home)
        if base_cfg_dir is not None:
            # 使用 Equinox 官方级联配置避免多 JVM 并发争抢 .fileTableLock，也避免复制旧 config.ini
            args.extend(
                [
                    f"-Dosgi.sharedConfiguration.area={base_cfg_dir}",
                    "-Dosgi.sharedConfiguration.area.readOnly=true",
                    "-Dosgi.configuration.cascaded=true",
                ]
            )
        args.extend(["-jar", str(entry)])
        if base_cfg_dir is not None:
            args.extend(["-configuration", str(cfg_area_dir)])
        args.extend(["-data", str(data_dir)])
    else:
        command = str(entry)
        args = [f"--jvm-arg=-Xmx{config.jdtls_xmx}"]
        if config.maven_local_repo:
            m2_abs = Path(config.maven_local_repo).expanduser().resolve(strict=False)
            args.append(f"--jvm-arg=-Dmaven.repo.local={m2_abs}")
        if env_probe.lombok.found and env_probe.lombok.path:
            args.append(f"--jvm-arg=-javaagent:{env_probe.lombok.path}")
        args.extend(["-data", str(data_dir)])

    if override and override.extra_args:
        args.extend(override.extra_args)

    java_settings: dict = {
        "autobuild": {"enabled": False},
        "import": {
            "maven": {"enabled": True},
            "gradle": {"enabled": True},
        },
    }
    java_config: dict = {}
    if config.java_runtimes:
        java_config["runtimes"] = list(config.java_runtimes)
    maven_cfg: dict = {}
    if config.maven_user_settings:
        maven_cfg["userSettings"] = str(
            Path(config.maven_user_settings).expanduser().resolve(strict=False)
        )
    if config.maven_global_settings:
        maven_cfg["globalSettings"] = str(
            Path(config.maven_global_settings).expanduser().resolve(strict=False)
        )
    if maven_cfg:
        java_config["maven"] = maven_cfg
    if java_config:
        java_settings["configuration"] = java_config

    init_opts: dict = {
        "bundles": [],
        "settings": {"java": java_settings},
    }
    if override and override.initialization_options:
        init_opts = _deep_merge(init_opts, override.initialization_options)

    return (
        LspServerSpec(
            server_id="jdtls",
            languages=["java"],
            file_extensions=[".java"],
            marker_files=["pom.xml", "build.gradle", "build.gradle.kts"],
            command=command,
            args=args,
            env=env,
            initialization_options=init_opts,
            workspace_data_dir=str(data_dir),
        ),
        warnings,
    )


def _find_vue_ts_plugin(workspace_root: Path) -> Path | None:
    candidate = workspace_root / "node_modules" / "@vue" / "typescript-plugin"
    if candidate.is_dir():
        return candidate.resolve(strict=False)
    return None


def build_vtsls_spec(
    workspace_root: Path,
    config: LspConfig,
    env_probe: LspEnvProbeResult,
    *,
    override: LspServerOverride | None = None,
) -> tuple[LspServerSpec | None, list[str]]:
    """构造 vtsls 启动规范（TS/JS 通用，检测到 Vue 依赖时自动挂载 @vue/typescript-plugin）。"""
    warnings: list[str] = []
    if not env_probe.vtsls.found or not env_probe.vtsls.path:
        warnings.append(env_probe.vtsls.detail or "未检测到 vtsls")
        return None, warnings

    env = _build_subprocess_env(env_probe, config, override)
    command = override.command if (override and override.command) else env_probe.vtsls.path
    args = list(override.args) if (override and override.args is not None) else ["--stdio"]
    if override and override.extra_args:
        args.extend(override.extra_args)

    init_opts: dict = {}
    vue_plugin = _find_vue_ts_plugin(workspace_root)
    if vue_plugin is not None:
        init_opts["vtsls"] = {
            "tsserver": {
                "globalPlugins": [
                    {
                        "name": "@vue/typescript-plugin",
                        "location": str(vue_plugin),
                        "languages": ["vue"],
                        "configNamespace": "typescript",
                    }
                ]
            }
        }
    if override and override.initialization_options:
        init_opts.update(override.initialization_options)

    return (
        LspServerSpec(
            server_id="vtsls",
            languages=["typescript", "vue"],
            file_extensions=[".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".vue"],
            marker_files=["package.json", "tsconfig.json"],
            command=command,
            args=args,
            env=env,
            initialization_options=init_opts,
        ),
        warnings,
    )


def resolve_server_specs(
    workspace_root: str | Path,
    config: LspConfig | None = None,
    *,
    env_probe: LspEnvProbeResult | None = None,
    languages: list[str] | None = None,
    cache_root: Path | None = None,
) -> tuple[list[LspServerSpec], list[str]]:
    """根据项目语言与探测结果返回可用 LSP Server 规范列表与诊断警告。"""
    root = Path(workspace_root).resolve(strict=False)
    cfg = config or LspConfig()
    probe = env_probe or probe_lsp_environment(root, cfg, run_version=False)
    target_langs = list(languages) if languages is not None else detect_project_languages(root)

    specs: list[LspServerSpec] = []
    warnings: list[str] = []

    if "java" in target_langs:
        ov = cfg.servers.get("jdtls")
        if ov is None or ov.enabled:
            spec, w = build_jdtls_spec(root, cfg, probe, cache_root=cache_root, override=ov)
            warnings.extend(w)
            if spec is not None:
                specs.append(spec)

    if "typescript" in target_langs or "vue" in target_langs:
        ov = cfg.servers.get("vtsls")
        if ov is None or ov.enabled:
            spec, w = build_vtsls_spec(root, cfg, probe, override=ov)
            warnings.extend(w)
            if spec is not None:
                specs.append(spec)

    return specs, warnings
