"""不修改 pom.xml 的多会话 Maven 本地仓库防污染隔离策略（兼容 Maven 3.9+ 与 < 3.9）。"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel

_MAVEN_VERSION_RE = re.compile(r"Apache Maven\s+(\d+)\.(\d+)(?:\.(\d+))?")
_MVN_INSTALL_RE = re.compile(
    r"(?:^|[;&|()\s`'\"])(?:\./)?mvn(?:d|w)?\b[^;&|\n]*\binstall\b",
    re.IGNORECASE,
)


class MavenIsolationMode(StrEnum):
    """按本机 Maven 版本与 OS CoW 能力自动选择的本地仓隔离策略。"""

    SPLIT_LOCAL_TAIL = "split_local_tail"  # Maven >= 3.9.0: -Dmaven.repo.local + .tail
    COW_CLONE = "cow_clone"  # Maven < 3.9.0 + macOS APFS / Linux reflink
    PRIVATE_EMPTY_REPO = "private_empty_repo"  # 无 CoW：空私有仓（需联网或离线镜像）


class MavenIsolationPlan(BaseModel):
    """单个会话执行 Maven install 时的无侵入隔离参数计划。"""

    mode: MavenIsolationMode
    maven_version: tuple[int, int, int] | None = None
    session_repo_dir: str
    base_repo_dir: str
    jvm_args: list[str]
    needs_cow_clone: bool = False
    warning: str | None = None


def parse_maven_version(output: str) -> tuple[int, int, int] | None:
    """从 `mvn --version` 输出中解析 (major, minor, patch)。"""
    match = _MAVEN_VERSION_RE.search(output or "")
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2))
    patch = int(match.group(3) or 0)
    return (major, minor, patch)


def detect_maven_version() -> tuple[int, int, int] | None:
    """探测本机默认 `mvn --version`（不存在或失败时返回 None）。"""
    mvn_bin = shutil.which("mvn")
    if mvn_bin is None:
        return None
    try:
        proc = subprocess.run(
            [mvn_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_maven_version(proc.stdout or proc.stderr)


def supports_split_local_repository(version: tuple[int, int, int] | None) -> bool:
    """Maven >= 3.9.0 原生支持 `-Dmaven.repo.local` + `-Dmaven.repo.local.tail`（不依赖 .head）。"""
    if version is None:
        return False
    return (version[0], version[1]) >= (3, 9)


def build_maven_isolation_plan(
    *,
    session_temp_dir: str | Path,
    base_repo_dir: str | Path | None = None,
    project_root: str | Path | None = None,
    maven_version: tuple[int, int, int] | None = None,
    platform: str | None = None,
) -> MavenIsolationPlan:
    """在不修改 pom.xml 的前提下生成跨版本 Maven 本地仓库防污染隔离计划。"""
    plat = platform or sys.platform
    if base_repo_dir is not None:
        base_repo = Path(base_repo_dir).expanduser().resolve(strict=False)
    else:
        from autodeme.semantic.env_detect import resolve_maven_local_repo

        resolved = resolve_maven_local_repo(project_root=project_root)
        base_repo = Path(resolved.path)
    session_repo = (Path(session_temp_dir).expanduser().resolve(strict=False)) / "m2-local"

    if supports_split_local_repository(maven_version):
        return MavenIsolationPlan(
            mode=MavenIsolationMode.SPLIT_LOCAL_TAIL,
            maven_version=maven_version,
            session_repo_dir=str(session_repo),
            base_repo_dir=str(base_repo),
            jvm_args=[
                f"-Dmaven.repo.local={session_repo}",
                f"-Dmaven.repo.local.tail={base_repo}",
            ],
            needs_cow_clone=False,
            warning=(
                "实测注意：Maven 3.10+ 会对 target/*.jar 与本地仓使用硬链接（共享 inode）；"
                "在独立 git worktree（新 target/）中完全隔离；若在复用 target/ 的目录运行，"
                "请务必配合 `clean`（如 `mvn clean install`）防止原地覆盖 ~/.m2/repository。"
            ),
        )

    # Maven < 3.9.0（或版本未知）：严禁 cp -al 硬链接；仅在 macOS/Linux 上优先尝试 CoW 克隆
    if plat == "darwin" or plat.startswith("linux"):
        return MavenIsolationPlan(
            mode=MavenIsolationMode.COW_CLONE,
            maven_version=maven_version,
            session_repo_dir=str(session_repo),
            base_repo_dir=str(base_repo),
            jvm_args=[f"-Dmaven.repo.local={session_repo}"],
            needs_cow_clone=True,
            warning=(
                "检测到 Maven < 3.9（不支持 .tail），将使用写时复制（CoW）克隆会话私有仓"
                "（严禁 cp -al 硬链接），避免覆盖共享 ~/.m2/repository。"
            ),
        )

    return MavenIsolationPlan(
        mode=MavenIsolationMode.PRIVATE_EMPTY_REPO,
        maven_version=maven_version,
        session_repo_dir=str(session_repo),
        base_repo_dir=str(base_repo),
        jvm_args=[f"-Dmaven.repo.local={session_repo}"],
        needs_cow_clone=False,
        warning=(
            "当前平台不支持 CoW 且 Maven < 3.9：建议优先改用 Reactor `mvn package` / "
            "`-pl <mod> -am`，或使用独立空私有仓 `-Dmaven.repo.local`。"
        ),
    )


def prepare_cow_repo_clone(base_repo_dir: str | Path, session_repo_dir: str | Path) -> bool:
    """使用 APFS `cp -cR` 或 Linux `cp -r --reflink=auto` 执行 CoW 克隆（绝不使用 cp -al）。"""
    src = Path(base_repo_dir)
    dst = Path(session_repo_dir)
    if dst.exists():
        return True
    if not src.is_dir():
        dst.mkdir(parents=True, exist_ok=True)
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["cp", "-cR", str(src), str(dst)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return proc.returncode == 0
    if sys.platform.startswith("linux"):
        proc = subprocess.run(
            ["cp", "-r", "--reflink=auto", str(src), str(dst)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return proc.returncode == 0
    return False


def check_bash_maven_install_isolation(command: str) -> tuple[bool, str]:
    """Bash 防火墙：拦截无隔离参数的裸 `mvn install`，防止多会话互相覆盖共享 ~/.m2/repository。"""
    raw = (command or "").strip()
    if not raw or not _MVN_INSTALL_RE.search(raw):
        return True, ""
    if "maven.repo.local=" in raw or "-s " in raw or "--settings " in raw:
        return True, ""
    return (
        False,
        "拒绝执行未隔离的裸 `mvn install`（多会话并行会覆盖共享 ~/.m2/repository）："
        "请优先改用 `mvn -o -DskipTests package` / `-pl <mod> -am`，"
        "或显式携带 `-Dmaven.repo.local=<session_m2> -Dmaven.repo.local.tail=~/.m2/repository`"
        "（Maven < 3.9 使用 CoW 克隆私有仓并传 `-Dmaven.repo.local=<session_m2>`）。",
    )
