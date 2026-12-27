"""多源只读运行环境与项目语言探测（Java/JDK/Maven/Gradle/Lombok/jdt.ls/Node/vtsls）。"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from autodeme.semantic.spec import (
    LspConfig,
    LspEnvProbeResult,
    LspToolStatus,
    MavenRepoResolution,
    default_lsp_cache_dir,
)

if TYPE_CHECKING:
    from autodeme.models import ToolchainEntry

WhichFn = Callable[[str], str | None]

_HOMEBREW_JDK_CANDIDATES: tuple[Path, ...] = (
    Path("/opt/homebrew/opt/openjdk@21/bin/java"),
    Path("/opt/homebrew/opt/openjdk@25/bin/java"),
    Path("/opt/homebrew/opt/openjdk/bin/java"),
    Path("/usr/local/opt/openjdk@21/bin/java"),
    Path("/usr/local/opt/openjdk/bin/java"),
)

_HOMEBREW_TOOL_CANDIDATES: dict[str, tuple[Path, ...]] = {
    "mvn": (Path("/opt/homebrew/bin/mvn"), Path("/usr/local/bin/mvn")),
    "gradle": (Path("/opt/homebrew/bin/gradle"), Path("/usr/local/bin/gradle")),
    "node": (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")),
}


def _parse_version_key(text: str) -> tuple[int, ...]:
    nums = [int(m) for m in re.findall(r"\d+", text)]
    return tuple(nums) if nums else (0,)


def _run_version(cmd: list[str], timeout: float = 2.5) -> str | None:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = (completed.stdout or completed.stderr or "").strip()
    if not output:
        return None
    first_line = output.splitlines()[0].strip()
    return first_line[:120]


def _resolve_binary_in_home(home: str | None, rel_bin: str) -> Path | None:
    if not home:
        return None
    base = Path(home).expanduser()
    candidate = base / rel_bin
    if candidate.is_file():
        return candidate.resolve(strict=False)
    if base.is_file():
        return base.resolve(strict=False)
    return None


def _probe_java(
    config: LspConfig,
    environ: Mapping[str, str],
    which_fn: WhichFn,
    *,
    run_version: bool,
) -> LspToolStatus:
    candidates: list[tuple[Path | str | None, str]] = [
        (_resolve_binary_in_home(config.java_home, "bin/java"), "config.java_home"),
        (_resolve_binary_in_home(environ.get("JAVA_HOME"), "bin/java"), "env.JAVA_HOME"),
        (which_fn("java"), "PATH"),
    ]
    for hb_path in _HOMEBREW_JDK_CANDIDATES:
        candidates.append((hb_path if hb_path.is_file() else None, "homebrew"))

    for raw, source in candidates:
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            version = _run_version([str(p), "-version"]) if run_version else None
            return LspToolStatus(
                name="java",
                found=True,
                path=str(p),
                version=version,
                source=source,
            )

    # macOS 兜底：/usr/libexec/java_home
    if run_version and Path("/usr/libexec/java_home").is_file():
        out = _run_version(["/usr/libexec/java_home"])
        if out and Path(out, "bin/java").is_file():
            java_bin = Path(out, "bin/java")
            return LspToolStatus(
                name="java",
                found=True,
                path=str(java_bin),
                version=_run_version([str(java_bin), "-version"]),
                source="macos.java_home",
            )

    return LspToolStatus(
        name="java",
        found=False,
        detail="未检测到 JDK，请配置 JAVA_HOME 或在项目设置中指定 java_home（jdt.ls 需 JDK 21+）",
    )


def _probe_simple_tool(
    name: str,
    config_home: str | None,
    config_label: str,
    environ: Mapping[str, str],
    which_fn: WhichFn,
    *,
    version_args: list[str],
    run_version: bool,
    extra_candidates: tuple[Path, ...] = (),
) -> LspToolStatus:
    candidates: list[tuple[Path | str | None, str]] = [
        (_resolve_binary_in_home(config_home, f"bin/{name}"), config_label),
        (which_fn(name), "PATH"),
    ]
    env_home = environ.get(f"{name.upper()}_HOME")
    if env_home:
        candidates.insert(
            1, (_resolve_binary_in_home(env_home, f"bin/{name}"), f"env.{name.upper()}_HOME")
        )
    for p in extra_candidates:
        candidates.append((p if p.is_file() else None, "standard_path"))

    for raw, source in candidates:
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            version = _run_version([str(p), *version_args]) if run_version else None
            return LspToolStatus(
                name=name,
                found=True,
                path=str(p),
                version=version,
                source=source,
            )

    return LspToolStatus(name=name, found=False, detail=f"未检测到 {name}")


def _probe_lombok(m2_repo: Path | None = None) -> LspToolStatus:
    repo = m2_repo or (Path.home() / ".m2" / "repository")
    lombok_dir = repo / "org" / "projectlombok" / "lombok"
    if not lombok_dir.is_dir():
        return LspToolStatus(
            name="lombok",
            found=False,
            detail=f"未在本地 Maven 仓库检测到 lombok.jar: {lombok_dir}",
        )

    jars: list[tuple[tuple[int, ...], Path]] = []
    for jar in lombok_dir.glob("*/lombok-*.jar"):
        if jar.name.endswith(("-sources.jar", "-javadoc.jar")):
            continue
        if jar.is_file():
            jars.append((_parse_version_key(jar.parent.name), jar.resolve(strict=False)))

    if not jars:
        return LspToolStatus(
            name="lombok",
            found=False,
            detail=f"未在 {lombok_dir} 下找到有效 lombok-*.jar",
        )

    jars.sort(key=lambda item: item[0], reverse=True)
    best_jar = jars[0][1]
    return LspToolStatus(
        name="lombok",
        found=True,
        path=str(best_jar),
        version=best_jar.parent.name,
        source="m2_repository",
    )


def _find_jdtls_entry(base: Path) -> tuple[Path | None, str | None]:
    """优先使用 equinox launcher JAR（便于注入级联只读配置与 JVM 参数），次选 bin/jdtls。"""
    if base.is_file():
        return base.resolve(strict=False), "binary"
    if not base.is_dir():
        return None, None
    launchers = sorted(base.glob("plugins/org.eclipse.equinox.launcher_*.jar"))
    if launchers:
        return launchers[-1].resolve(strict=False), "launcher_jar"
    bin_entry = base / "bin" / "jdtls"
    if bin_entry.is_file():
        return bin_entry.resolve(strict=False), "binary"
    return None, None


def _probe_jdtls(
    config: LspConfig,
    environ: Mapping[str, str],
    which_fn: WhichFn,
    cache_dir: Path,
) -> LspToolStatus:
    dir_candidates: list[tuple[Path | None, str]] = [
        (Path(config.jdtls_home).expanduser() if config.jdtls_home else None, "config.jdtls_home"),
        (
            Path(environ["JDTLS_HOME"]).expanduser() if environ.get("JDTLS_HOME") else None,
            "env.JDTLS_HOME",
        ),
        (cache_dir / "jdtls", "autodeme_cache"),
    ]
    for base, source in dir_candidates:
        if base is None:
            continue
        entry, kind = _find_jdtls_entry(base)
        if entry is not None:
            return LspToolStatus(
                name="jdtls",
                found=True,
                path=str(entry),
                source=source,
                detail=kind,
            )

    path_entry = which_fn("jdtls")
    if path_entry:
        return LspToolStatus(
            name="jdtls",
            found=True,
            path=str(Path(path_entry)),
            source="PATH",
            detail="binary",
        )

    return LspToolStatus(
        name="jdtls",
        found=False,
        detail=f"未检测到 jdt.ls（可配置 jdtls_home / JDTLS_HOME 或放置于 {cache_dir / 'jdtls'}）",
    )


def _probe_vtsls(
    config: LspConfig,
    project_root: Path | None,
    which_fn: WhichFn,
    *,
    run_version: bool,
) -> LspToolStatus:
    candidates: list[tuple[Path | str | None, str]] = [
        (Path(config.vtsls_path).expanduser() if config.vtsls_path else None, "config.vtsls_path"),
    ]
    if project_root is not None:
        local_bin = project_root / "node_modules" / ".bin" / "vtsls"
        candidates.append((local_bin if local_bin.is_file() else None, "project.node_modules"))
    candidates.append((which_fn("vtsls"), "PATH"))

    for raw, source in candidates:
        if not raw:
            continue
        p = Path(raw)
        if p.is_file():
            version = _run_version([str(p), "--version"]) if run_version else None
            return LspToolStatus(
                name="vtsls",
                found=True,
                path=str(p),
                version=version,
                source=source,
            )

    return LspToolStatus(
        name="vtsls",
        found=False,
        detail="未检测到 vtsls（可通过 npm install -g @vtsls/language-server 或项目本地安装）",
    )


_PLACEHOLDER_RE = re.compile(r"\$\{([^}]+)\}")


def _find_mvn_config_file(project_root: Path | None) -> tuple[Path | None, Path | None]:
    """从 project_root 向上定位 `.mvn/maven.config`，返回 (config_file, repo_root)。"""
    if project_root is None:
        return None, None
    cur = project_root.resolve(strict=False)
    for parent in (cur, *cur.parents):
        candidate = parent / ".mvn" / "maven.config"
        if candidate.is_file():
            return candidate, parent
        if (parent / ".git").exists():
            break
    return None, None


def _parse_maven_cli_tokens(tokens: list[str]) -> tuple[str | None, str | None, str | None]:
    """从 CLI 参数列表中提取 (-Dmaven.repo.local, -s/--settings, -gs/--global-settings)。"""
    repo_local: str | None = None
    user_settings: str | None = None
    global_settings: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.startswith("-Dmaven.repo.local="):
            repo_local = tok.split("=", 1)[1].strip()
        elif tok in {"-s", "--settings"} and i + 1 < len(tokens):
            user_settings = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--settings="):
            user_settings = tok.split("=", 1)[1].strip()
        elif tok in {"-gs", "--global-settings"} and i + 1 < len(tokens):
            global_settings = tokens[i + 1].strip()
            i += 1
        elif tok.startswith("--global-settings="):
            global_settings = tok.split("=", 1)[1].strip()
        i += 1
    return repo_local, user_settings, global_settings


def _expand_maven_placeholders(
    raw: str,
    *,
    home_dir: Path,
    environ: Mapping[str, str],
    maven_home: Path | None,
) -> tuple[str, bool]:
    """展开 `${user.home}` / `~` / `${env.VAR}` / `${maven.home}`。"""
    text = raw.strip()
    if text.startswith("~"):
        text = str(home_dir) + text[1:]

    unresolved = False

    def _repl(match: re.Match[str]) -> str:
        nonlocal unresolved
        key = match.group(1).strip()
        if key == "user.home":
            return str(home_dir)
        if key == "maven.home" and maven_home is not None:
            return str(maven_home)
        if key.startswith("env."):
            env_name = key[4:]
            if env_name in environ:
                return environ[env_name]
        unresolved = True
        return match.group(0)

    return _PLACEHOLDER_RE.sub(_repl, text), unresolved


def _read_settings_local_repo(
    settings_path: Path,
    *,
    home_dir: Path,
    environ: Mapping[str, str],
    maven_home: Path | None,
) -> tuple[str | None, str | None]:
    """静态解析 Maven settings.xml 中的 `<localRepository>`（兼容命名空间与注释）。"""
    try:
        tree = ET.parse(settings_path)
    except (OSError, ET.ParseError) as exc:
        return None, f"解析 {settings_path} 失败: {exc}"
    root = tree.getroot()
    for elem in root:
        tag = elem.tag.rsplit("}", 1)[-1]
        if tag == "localRepository" and elem.text and elem.text.strip():
            expanded, unresolved = _expand_maven_placeholders(
                elem.text.strip(),
                home_dir=home_dir,
                environ=environ,
                maven_home=maven_home,
            )
            if unresolved:
                return None, f"{settings_path} 的 <localRepository> 含未解析占位符: {elem.text}"
            return expanded, None
    return None, None


def _resolve_maven_home_dir(
    config: LspConfig,
    environ: Mapping[str, str],
    mvn_path: str | None,
) -> Path | None:
    if config.maven_home:
        return Path(config.maven_home).expanduser().resolve(strict=False)
    for key in ("MAVEN_HOME", "M2_HOME"):
        val = environ.get(key)
        if val:
            return Path(val).expanduser().resolve(strict=False)
    if mvn_path:
        resolved = Path(mvn_path).resolve(strict=False)
        if resolved.parent.name == "bin":
            return resolved.parent.parent
    return None


def _looks_like_misplaced_m2_root(repo_path: Path, home_dir: Path) -> bool:
    return repo_path.resolve(strict=False) == (home_dir / ".m2").resolve(strict=False)


def _scan_settings_candidates(
    home_dir: Path,
    *,
    exclude_path: Path | None,
    environ: Mapping[str, str],
    maven_home: Path | None,
) -> list[str]:
    m2_dir = home_dir / ".m2"
    if not m2_dir.is_dir():
        return []
    candidates: list[str] = []
    excluded = exclude_path.resolve(strict=False) if exclude_path else None
    for f in sorted(m2_dir.glob("settings*.xml")):
        if f.name in {"settings.xml", "settings-security.xml"}:
            continue
        if excluded is not None and f.resolve(strict=False) == excluded:
            continue
        val, _err = _read_settings_local_repo(
            f, home_dir=home_dir, environ=environ, maven_home=maven_home
        )
        candidates.append(f"{f} -> {val}" if val else str(f))
    return candidates


def resolve_maven_local_repo(
    project_root: str | Path | None = None,
    config: LspConfig | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    cli_args: list[str] | None = None,
    mvn_path: str | None = None,
    home_dir: Path | None = None,
    deep_evaluate: bool = False,
) -> MavenRepoResolution:
    """自适应确定性解析用户/项目实际 Maven 本地仓库路径（零改 pom.xml、零新依赖）。"""
    cfg = config or LspConfig()
    env = os.environ if environ is None else environ
    home = (home_dir or Path.home()).resolve(strict=False)
    root = Path(project_root).resolve(strict=False) if project_root else None
    mvn_home = _resolve_maven_home_dir(cfg, env, mvn_path)

    warnings: list[str] = []
    resolved_path: Path | None = None
    source = "default"
    used_settings: Path | None = None

    def _to_abs(raw_val: str, base: Path | None) -> Path:
        p = Path(raw_val).expanduser()
        if p.is_absolute():
            return p.resolve(strict=False)
        anchor = base or root or home
        return (anchor / p).resolve(strict=False)

    cli_repo, cli_user_s, cli_global_s = _parse_maven_cli_tokens(list(cli_args or []))

    cfg_file, cfg_root = _find_mvn_config_file(root)
    cfg_repo = cfg_user_s = cfg_global_s = None
    if cfg_file is not None:
        try:
            raw_lines = [
                line.strip()
                for line in cfg_file.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            tokens = shlex.split(" ".join(raw_lines))
            cfg_repo, cfg_user_s, cfg_global_s = _parse_maven_cli_tokens(tokens)
        except (OSError, ValueError) as exc:
            warnings.append(f"读取 {cfg_file} 失败: {exc}")

    env_args_repo = env_args_user_s = env_args_global_s = None
    raw_maven_args = env.get("MAVEN_ARGS", "").strip()
    if raw_maven_args:
        try:
            env_args_repo, env_args_user_s, env_args_global_s = _parse_maven_cli_tokens(
                shlex.split(raw_maven_args)
            )
        except ValueError as exc:
            warnings.append(f"解析 MAVEN_ARGS 失败: {exc}")

    direct_candidates = [
        ("config.maven_local_repo", cfg.maven_local_repo, root),
        ("cli.-Dmaven.repo.local", cli_repo, root),
        (".mvn/maven.config", cfg_repo, cfg_root),
        ("env.MAVEN_ARGS", env_args_repo, root),
    ]
    for src_name, raw_val, anchor in direct_candidates:
        if not raw_val:
            continue
        expanded, unresolved = _expand_maven_placeholders(
            raw_val, home_dir=home, environ=env, maven_home=mvn_home
        )
        if unresolved:
            warnings.append(f"{src_name} 含未解析占位符: {raw_val}")
            continue
        resolved_path = _to_abs(expanded, anchor)
        source = src_name
        break

    if resolved_path is None:
        user_settings_raw = cli_user_s or cfg_user_s or env_args_user_s or cfg.maven_user_settings
        if user_settings_raw:
            exp_s, unres_s = _expand_maven_placeholders(
                user_settings_raw, home_dir=home, environ=env, maven_home=mvn_home
            )
            user_settings_path = (
                None if unres_s else _to_abs(exp_s, cfg_root if cfg_user_s else root)
            )
            if unres_s:
                warnings.append(f"用户 settings 路径含未解析占位符: {user_settings_raw}")
        else:
            default_user_s = home / ".m2" / "settings.xml"
            user_settings_path = default_user_s if default_user_s.is_file() else None

        if user_settings_path is not None and user_settings_path.is_file():
            val, err = _read_settings_local_repo(
                user_settings_path, home_dir=home, environ=env, maven_home=mvn_home
            )
            if err:
                warnings.append(err)
            if val:
                resolved_path = _to_abs(val, root)
                source = "user_settings"
                used_settings = user_settings_path

    if resolved_path is None:
        global_s_raw = (
            cli_global_s or cfg_global_s or env_args_global_s or cfg.maven_global_settings
        )
        if global_s_raw:
            exp_g, unres_g = _expand_maven_placeholders(
                global_s_raw, home_dir=home, environ=env, maven_home=mvn_home
            )
            global_s_path = None if unres_g else _to_abs(exp_g, cfg_root if cfg_global_s else root)
            if unres_g:
                warnings.append(f"全局 settings 路径含未解析占位符: {global_s_raw}")
        elif mvn_home is not None:
            g_cand = mvn_home / "conf" / "settings.xml"
            global_s_path = g_cand if g_cand.is_file() else None
        else:
            global_s_path = None

        if global_s_path is not None and global_s_path.is_file():
            val, err = _read_settings_local_repo(
                global_s_path, home_dir=home, environ=env, maven_home=mvn_home
            )
            if err:
                warnings.append(err)
            if val:
                resolved_path = _to_abs(val, root)
                source = "global_settings"
                used_settings = global_s_path

    if deep_evaluate and resolved_path is None and mvn_path and root is not None:
        if (root / "pom.xml").is_file():
            try:
                proc = subprocess.run(
                    [
                        mvn_path,
                        "-o",
                        "-q",
                        "-N",
                        "help:evaluate",
                        "-Dexpression=settings.localRepository",
                        "-DforceStdout",
                    ],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
                if proc.returncode == 0 and lines:
                    cand = Path(lines[-1]).expanduser().resolve(strict=False)
                    if cand.exists():
                        resolved_path = cand
                        source = "mvn.help_evaluate"
            except (OSError, subprocess.TimeoutExpired) as exc:
                warnings.append(f"mvn help:evaluate 动态探测失败: {exc}")

    if resolved_path is None:
        resolved_path = (home / ".m2" / "repository").resolve(strict=False)
        source = "default"

    if _looks_like_misplaced_m2_root(resolved_path, home):
        warnings.append(
            f"检测到本地仓库指向了 {resolved_path} 而非标准 {home / '.m2' / 'repository'}，"
            "请确认是否漏掉了 `/repository` 后缀。"
        )
    exists = resolved_path.is_dir()
    if not exists and source != "default":
        warnings.append(f"解析到的 Maven 本地仓库目录当前尚不存在: {resolved_path}")

    extra_candidates = _scan_settings_candidates(
        home, exclude_path=used_settings, environ=env, maven_home=mvn_home
    )
    return MavenRepoResolution(
        path=str(resolved_path),
        source=source,
        exists=exists,
        settings_file=str(used_settings) if used_settings else None,
        candidates=extra_candidates,
        warnings=warnings,
    )


def probe_lsp_environment(
    project_root: str | Path | None = None,
    config: LspConfig | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    which_fn: WhichFn | None = None,
    m2_repo: Path | None = None,
    run_version: bool = True,
) -> LspEnvProbeResult:
    """只读探测本机及项目级 LSP 工具链状态。"""
    cfg = config or LspConfig()
    env = os.environ if environ is None else environ
    which = shutil.which if which_fn is None else which_fn
    root = Path(project_root).resolve(strict=False) if project_root else None
    cache_dir = default_lsp_cache_dir(cfg)
    mvn_probe = _probe_simple_tool(
        "mvn",
        cfg.maven_home,
        "config.maven_home",
        env,
        which,
        version_args=["-version"],
        run_version=run_version,
        extra_candidates=_HOMEBREW_TOOL_CANDIDATES["mvn"],
    )
    effective_m2 = m2_repo
    if effective_m2 is None:
        repo_res = resolve_maven_local_repo(
            root,
            cfg,
            environ=env,
            mvn_path=mvn_probe.path if mvn_probe.found else None,
        )
        effective_m2 = Path(repo_res.path)

    return LspEnvProbeResult(
        java=_probe_java(cfg, env, which, run_version=run_version),
        mvn=mvn_probe,
        gradle=_probe_simple_tool(
            "gradle",
            cfg.gradle_home,
            "config.gradle_home",
            env,
            which,
            version_args=["-version"],
            run_version=run_version,
            extra_candidates=_HOMEBREW_TOOL_CANDIDATES["gradle"],
        ),
        lombok=_probe_lombok(m2_repo=effective_m2),
        jdtls=_probe_jdtls(cfg, env, which, cache_dir),
        node=_probe_simple_tool(
            "node",
            cfg.node_path,
            "config.node_path",
            env,
            which,
            version_args=["--version"],
            run_version=run_version,
            extra_candidates=_HOMEBREW_TOOL_CANDIDATES["node"],
        ),
        vtsls=_probe_vtsls(cfg, root, which, run_version=run_version),
    )


_IGNORED_SUBDIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".autodeme",
        ".codebuddy",
        ".idea",
        ".vscode",
        "node_modules",
        "dist",
        "build",
        "target",
    }
)


def _iter_monorepo_roots(root: Path) -> list[Path]:
    """返回项目根目录及其一级常见子模块目录（不递归扫描深层目录）。"""
    roots = [root]
    if not root.is_dir():
        return roots
    try:
        for child in sorted(root.iterdir()):
            if (
                child.is_dir()
                and child.name not in _IGNORED_SUBDIRS
                and not child.name.startswith(".")
            ):
                roots.append(child)
    except OSError:
        pass
    return roots


def detect_project_languages(project_root: str | Path) -> list[str]:
    """根据项目根目录及一级子目录（Monorepo）的标记文件推断语言栈。"""
    root = Path(project_root).resolve(strict=False)
    languages: list[str] = []

    java_markers = (
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "settings.gradle.kts",
    )
    for candidate in _iter_monorepo_roots(root):
        if "java" not in languages and any((candidate / m).exists() for m in java_markers):
            languages.append("java")

        pkg_json = candidate / "package.json"
        tsconfig_json = candidate / "tsconfig.json"
        has_vue = False
        if pkg_json.is_file():
            try:
                text = pkg_json.read_text(encoding="utf-8", errors="ignore")
                if '"vue"' in text or '"@vue/' in text:
                    has_vue = True
            except OSError:
                pass
        if "typescript" not in languages and (tsconfig_json.exists() or pkg_json.is_file()):
            languages.append("typescript")
        if "vue" not in languages and (
            has_vue
            or (candidate / "vite.config.ts").exists()
            or (candidate / "vite.config.js").exists()
        ):
            if has_vue or any(candidate.glob("src/**/*.vue")):
                languages.append("vue")

    return languages


def _safe_glob(base: Path, pattern: str) -> list[Path]:
    """安全 glob，缺失或无权限目录返回空列表。"""
    try:
        if not base.is_dir():
            return []
        return sorted(base.glob(pattern))
    except OSError:
        return []


def _toolchain_entry_id(kind: str, resolved_path: str) -> str:
    digest = hashlib.sha1(f"{kind}:{resolved_path}".encode()).hexdigest()[:10]
    return f"auto-{kind}-{digest}"


def _java_bin_in_home(home_dir: Path) -> Path | None:
    """从 JDK home 目录定位 java 可执行文件（兼容 Unix / Windows）。"""
    for rel in ("bin/java", "bin/java.exe"):
        cand = home_dir / rel
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _mvn_bin_in_home(home_dir: Path) -> Path | None:
    """从 Maven home 目录定位 mvn 可执行文件（兼容 Unix / Windows）。"""
    for rel in ("bin/mvn", "bin/mvn.cmd", "bin/mvn.bat"):
        cand = home_dir / rel
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _derive_toolchain_name(kind: str, path: Path, version: str) -> str:
    if version:
        return f"{kind.capitalize()} ({version})"
    parts = path.parts
    hint = path.parent.parent.name if path.parent.name == "bin" and len(parts) >= 3 else path.name
    return f"{kind.capitalize()} ({hint})"


def discover_toolchains(*, run_version: bool = True) -> list[ToolchainEntry]:
    """跨平台自动发现本机工具链（Git / 多 JDK / 多 Node / Maven）。

    按解析后的绝对路径去重并保持发现顺序；每种 kind 的第一项标记 ``is_default=True``。
    """
    from autodeme.models import ToolchainEntry

    home = Path.home()
    env = os.environ
    seen_paths: set[tuple[str, str]] = set()
    has_default: set[str] = set()
    results: list[ToolchainEntry] = []

    def _add(
        kind: Literal["git", "java", "node", "maven"],
        raw: Path | str | None,
        version_args: list[str],
    ) -> None:
        if not raw:
            return
        try:
            p = Path(raw).expanduser()
            if not p.is_file():
                return
            resolved = str(p.resolve(strict=False))
        except OSError:
            return
        dedupe_key = (kind, resolved)
        if dedupe_key in seen_paths:
            return
        seen_paths.add(dedupe_key)
        version = (_run_version([resolved, *version_args]) or "") if run_version else ""
        is_default = kind not in has_default
        if is_default:
            has_default.add(kind)
        results.append(
            ToolchainEntry(
                id=_toolchain_entry_id(kind, resolved),
                kind=kind,
                name=_derive_toolchain_name(kind, Path(resolved), version),
                path=resolved,
                version=version,
                source="auto",
                is_default=is_default,
            )
        )

    # 1. Git
    _add("git", shutil.which("git"), ["--version"])
    _add("git", Path(r"C:\Program Files\Git\cmd\git.exe"), ["--version"])
    local_app_data = env.get("LOCALAPPDATA")
    if local_app_data:
        _add(
            "git",
            Path(local_app_data) / "Programs" / "Git" / "cmd" / "git.exe",
            ["--version"],
        )

    # 2. Java (支持多 JDK)
    java_home_env = env.get("JAVA_HOME")
    if java_home_env:
        _add("java", _java_bin_in_home(Path(java_home_env)), ["-version"])
    _add("java", shutil.which("java"), ["-version"])
    for jvm_home in _safe_glob(Path("/Library/Java/JavaVirtualMachines"), "*/Contents/Home"):
        _add("java", _java_bin_in_home(jvm_home), ["-version"])
    for jdk_dir in _safe_glob(home / ".cache" / "autodeme", "jdk*"):
        _add("java", _java_bin_in_home(jdk_dir), ["-version"])
    for jdk_dir in _safe_glob(home / ".jdks", "*"):
        _add("java", _java_bin_in_home(jdk_dir), ["-version"])
    for jdk_dir in _safe_glob(home / ".sdkman" / "candidates" / "java", "*"):
        if jdk_dir.name != "current":
            _add("java", _java_bin_in_home(jdk_dir), ["-version"])
    for brew_root in (Path("/opt/homebrew/opt"), Path("/usr/local/opt")):
        for jdk_dir in _safe_glob(brew_root, "openjdk*/libexec/openjdk.jdk/Contents/Home"):
            _add("java", _java_bin_in_home(jdk_dir), ["-version"])
    for jvm_dir in _safe_glob(Path("/usr/lib/jvm"), "*"):
        _add("java", _java_bin_in_home(jvm_dir), ["-version"])
    for win_base, pattern in (
        (Path(r"C:\Program Files\Java"), "*"),
        (Path(r"C:\Program Files\Eclipse Adoptium"), "*"),
        (Path(r"C:\Program Files\Microsoft"), "jdk-*"),
        (Path(r"C:\Program Files\Amazon Corretto"), "*"),
    ):
        for jdk_dir in _safe_glob(win_base, pattern):
            _add("java", _java_bin_in_home(jdk_dir), ["-version"])

    # 3. Node (支持多版本：nvm / volta / fnm / mise)
    _add("node", shutil.which("node"), ["--version"])
    for node_bin in _safe_glob(home / ".nvm" / "versions" / "node", "*/bin/node"):
        _add("node", node_bin, ["--version"])
    for node_bin in _safe_glob(home / ".volta" / "tools" / "image" / "node", "*/bin/node"):
        _add("node", node_bin, ["--version"])
    app_data = env.get("APPDATA")
    if app_data:
        for node_bin in _safe_glob(Path(app_data) / "nvm", "*/node.exe"):
            _add("node", node_bin, ["--version"])
        for node_bin in _safe_glob(
            Path(app_data) / "fnm" / "node-versions", "*/installation/node.exe"
        ):
            _add("node", node_bin, ["--version"])
    if local_app_data:
        for node_bin in _safe_glob(
            Path(local_app_data) / "Volta" / "tools" / "image" / "node", "*/node.exe"
        ):
            _add("node", node_bin, ["--version"])
        for node_bin in _safe_glob(
            Path(local_app_data) / "mise" / "installs" / "node", "*/node.exe"
        ):
            _add("node", node_bin, ["--version"])
    _add("node", Path(r"C:\Program Files\nodejs\node.exe"), ["--version"])

    # 4. Maven (含 SDKMAN!)
    for env_key in ("MAVEN_HOME", "M2_HOME"):
        mvn_home = env.get(env_key)
        if mvn_home:
            _add("maven", _mvn_bin_in_home(Path(mvn_home)), ["-version"])
    for mvn_dir in _safe_glob(home / ".sdkman" / "candidates" / "maven", "*"):
        if mvn_dir.name != "current":
            _add("maven", _mvn_bin_in_home(mvn_dir), ["-version"])
    _add("maven", shutil.which("mvn"), ["-version"])

    return results


def detect_project_toolchain_hints(project_root: str | Path) -> dict[str, str]:
    """读取项目根目录版本声明文件（.java-version / .nvmrc / .node-version / .tool-versions）。"""
    root = Path(project_root)
    hints: dict[str, str] = {}
    if not root.is_dir():
        return hints

    def _read_first_token(p: Path) -> str | None:
        try:
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                cleaned = line.strip()
                if cleaned and not cleaned.startswith("#"):
                    return cleaned.lstrip("v")
        except OSError:
            return None
        return None

    jv = _read_first_token(root / ".java-version")
    if jv:
        hints["java"] = jv
    for fn in (".nvmrc", ".node-version"):
        nv = _read_first_token(root / fn)
        if nv:
            hints["node"] = nv
            break
    tv_path = root / ".tool-versions"
    if tv_path.is_file():
        try:
            for line in tv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and not parts[0].startswith("#"):
                    k = parts[0].lower()
                    val = parts[1].lstrip("v")
                    if k == "nodejs":
                        k = "node"
                    if k in {"java", "node", "maven", "git"} and k not in hints:
                        hints[k] = val
        except OSError:
            pass
    return hints


def build_toolchain_env(
    entries: list[ToolchainEntry],
    *,
    base_env: dict[str, str] | None = None,
    project_root: str | Path | None = None,
) -> dict[str, str]:
    """基于已登记工具链与项目 dotfile 构造子进程独立 env（绝不修改宿主全局 PATH）。"""
    env = dict(os.environ if base_env is None else base_env)
    hints = detect_project_toolchain_hints(project_root) if project_root else {}
    prepend_bins: list[str] = []

    def _pick(kind: str) -> ToolchainEntry | None:
        cands = [e for e in entries if e.kind == kind]
        if not cands:
            return None
        want = hints.get(kind)
        if want:
            for e in cands:
                if (e.version and want in e.version) or (want in e.name) or (want in e.path):
                    return e
        return next((e for e in cands if e.is_default), cands[0])

    for kind in ("java", "maven", "node", "git"):
        chosen = _pick(kind)
        if chosen is None:
            continue
        p = Path(chosen.path)
        if not p.exists():
            continue
        bin_dir = p.parent if p.is_file() else (p / "bin")
        if bin_dir.is_dir():
            s_bin = str(bin_dir)
            if s_bin not in prepend_bins:
                prepend_bins.append(s_bin)
        if kind == "java":
            java_home = p.parent.parent if p.is_file() and p.parent.name.lower() == "bin" else p
            env["JAVA_HOME"] = str(java_home)
        elif kind == "maven":
            mvn_home = p.parent.parent if p.is_file() and p.parent.name.lower() == "bin" else p
            env["MAVEN_HOME"] = str(mvn_home)

    if prepend_bins:
        cur_path = env.get("PATH", "")
        env["PATH"] = (
            os.pathsep.join([*prepend_bins, cur_path])
            if cur_path
            else os.pathsep.join(prepend_bins)
        )
    return env


def inspect_toolchain_path(
    raw_path: str | Path,
    *,
    entry_id: str | None = None,
    is_default: bool = False,
) -> ToolchainEntry | None:
    """根据用户选择的目录或可执行文件自动识别工具类型、真实版本号与显示名称。"""
    from autodeme.models import ToolchainEntry

    p = Path(raw_path).expanduser().resolve(strict=False)
    if not p.exists():
        return None

    candidates: list[tuple[str, Path, list[str]]] = []
    if p.is_file():
        stem = p.stem.lower()
        if stem == "git":
            candidates.append(("git", p, ["--version"]))
        elif stem == "java":
            candidates.append(("java", p, ["-version"]))
        elif stem == "node":
            candidates.append(("node", p, ["--version"]))
        elif stem in {"mvn", "mvnw"}:
            candidates.append(("maven", p, ["-version"]))
    else:
        for rel, kind, args in (
            ("bin/java", "java", ["-version"]),
            ("bin/java.exe", "java", ["-version"]),
            ("Contents/Home/bin/java", "java", ["-version"]),
            ("bin/mvn", "maven", ["-version"]),
            ("bin/mvn.cmd", "maven", ["-version"]),
            ("bin/node", "node", ["--version"]),
            ("node.exe", "node", ["--version"]),
            ("bin/git", "git", ["--version"]),
            ("cmd/git.exe", "git", ["--version"]),
        ):
            cand = p / rel
            if cand.is_file():
                candidates.append((kind, cand, args))

    for kind, exe, args in candidates:
        ver_text = _run_version([str(exe), *args]) or ""
        short_ver = ver_text.splitlines()[0].strip()[:40] if ver_text else ""
        label_prefix = {"git": "Git", "java": "Java", "node": "Node", "maven": "Maven"}[kind]
        name = f"{label_prefix} {short_ver}".strip() if short_ver else label_prefix
        return ToolchainEntry(
            id=entry_id or f"tc-{kind}-{abs(hash(str(exe))) % 1000000:06d}",
            kind=kind,  # type: ignore[arg-type]
            name=name,
            path=str(exe),
            version=short_ver,
            source="manual",
            is_default=is_default,
        )
    return None
