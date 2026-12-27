"""Windows ↔ WSL2 后端探测、配置持久化与子进程托管（仅 127.0.0.1 本机回环，零新增依赖）。"""

from __future__ import annotations

import atexit
import json
import logging
import shlex
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from autodeme.paths import get_user_data_dir

logger = logging.getLogger("autodeme.wsl")

BackendMode = Literal["native", "wsl"]
BACKEND_CONFIG_FILENAME = "desktop_backend.json"


@dataclass
class DesktopBackendConfig:
    """桌面客户端运行后端配置（保存在用户数据目录，启动 SQLite 前即可读取）。"""

    mode: BackendMode = "native"
    distro: str = ""
    python_bin: str = ""


def default_backend_config_path() -> Path:
    return get_user_data_dir() / BACKEND_CONFIG_FILENAME


def load_backend_config(path: Path | None = None) -> DesktopBackendConfig:
    target = Path(path) if path is not None else default_backend_config_path()
    if not target.is_file():
        return DesktopBackendConfig()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return DesktopBackendConfig()
    mode = str(raw.get("mode", "native")).strip().lower()
    if mode not in {"native", "wsl"}:
        mode = "native"
    return DesktopBackendConfig(
        mode=mode,  # type: ignore[arg-type]
        distro=str(raw.get("distro", "") or "").strip(),
        python_bin=str(raw.get("python_bin", "") or "").strip(),
    )


def save_backend_config(
    config: DesktopBackendConfig,
    path: Path | None = None,
) -> Path:
    target = Path(path) if path is not None else default_backend_config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(asdict(config), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return target


def is_running_in_wsl(*, proc_version_path: Path | None = None) -> bool:
    """检测当前进程是否运行在 WSL1/WSL2 Linux 环境内。"""
    if not sys.platform.startswith("linux"):
        return False
    probe = proc_version_path or Path("/proc/version")
    try:
        return "microsoft" in probe.read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


def decode_wsl_output(raw: bytes) -> str:
    """兼容 Windows `wsl.exe` 输出的 UTF-16LE（含 BOM/NUL）与 UTF-8。"""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw:
        try:
            return raw.decode("utf-16-le", errors="ignore").lstrip("\ufeff")
        except Exception:
            pass
    return raw.decode("utf-8", errors="ignore").lstrip("\ufeff")


_SKIP_WSL_DISTROS = frozenset({"docker-desktop", "docker-desktop-data"})


def detect_wsl_distros() -> list[str]:
    """在 Windows 上枚举已安装的可用 WSL 发行版名称；自动过滤 docker-desktop 内部发行版。"""
    if not sys.platform.startswith("win"):
        return []
    try:
        proc = subprocess.run(
            ["wsl.exe", "--list", "--quiet"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    text = decode_wsl_output(proc.stdout)
    distros: list[str] = []
    for line in text.splitlines():
        name = line.replace("\x00", "").strip()
        if name and name.lower() not in _SKIP_WSL_DISTROS and name not in distros:
            distros.append(name)
    return distros


def wsl_to_windows_path(path: Path | str) -> str:
    """在 WSL 内将 Linux 路径转换为 Windows 路径（调用 `wslpath -w`）。"""
    proc = subprocess.run(
        ["wslpath", "-w", str(path)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"wslpath 转换失败: {proc.stderr.strip()}")
    return proc.stdout.strip()


def apply_gh_proxy(url: str, proxy_prefix: str = "") -> str:
    """为 GitHub 下载链接可选拼接 GH-Proxy 加速前缀（非 GitHub 链接原样返回）。"""
    raw_url = (url or "").strip()
    prefix = (proxy_prefix or "").strip().rstrip("/")
    if not raw_url or not prefix:
        return raw_url
    if not raw_url.startswith(("https://github.com/", "https://raw.githubusercontent.com/")):
        return raw_url
    if raw_url.startswith(prefix + "/"):
        return raw_url
    return f"{prefix}/{raw_url}"


def windows_to_wsl_path(win_path: str) -> str:
    """纯确定性地将 Windows 路径转为 WSL `/mnt/<drive>/...` 路径。"""
    raw = (win_path or "").strip()
    if not raw:
        return ""
    if raw.startswith("/"):
        return raw
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        drive = raw[0].lower()
        rest = raw[2:].replace("\\", "/").lstrip("/")
        return f"/mnt/{drive}/{rest}" if rest else f"/mnt/{drive}"
    return raw.replace("\\", "/")


_WSL_FIND_PYTHON_SNIPPET = """
PATH="$HOME/.local/bin:$HOME/.pyenv/shims:/home/linuxbrew/.linuxbrew/bin:$PATH"
PATH="$HOME/miniconda3/bin:$HOME/anaconda3/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export PATH
PY=""
PY_VER=""
PY_OK=0
HAS_VENV=0
for cand in python3.14 python3.13 python3.12 python3.11 python3.10 python3 python; do
  BIN=$(command -v "$cand" 2>/dev/null || true)
  case "$BIN" in ""|/mnt/*) continue;; esac
  if [ ! -x "$BIN" ]; then continue; fi
  if "$BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$BIN"
    PY_VER=$("$BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' \\
      2>/dev/null || true)
    PY_OK=1
    HAS_VENV=$("$BIN" -c 'import venv; print(1)' 2>/dev/null || echo 0)
    break
  fi
done
""".strip()


@dataclass
class WslEnvStatus:
    """WSL 发行版运行环境探测结果。"""

    distro: str
    python_ok: bool = False
    python_version: str = ""
    python_path: str = ""
    has_venv_module: bool = False
    has_git: bool = False
    autodeme_path: str = ""
    error: str = ""

    @property
    def ready(self) -> bool:
        # 自包含 runtime 不依赖宿主 WSL 的 Python 版本
        return bool(self.autodeme_path)


def parse_wsl_probe_output(distro: str, text: str) -> WslEnvStatus:
    """解析 `probe_wsl_env` 输出的 `key=value` 状态行。"""
    kv: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    py_ver = kv.get("PY_VER", "")
    py_path = kv.get("PY_PATH", "")
    py_ok = kv.get("PY_OK", "0") == "1"
    has_venv = kv.get("HAS_VENV", "0") == "1"
    has_git = kv.get("HAS_GIT", "0") == "1"
    ad_path = kv.get("AUTODEME_PATH", "")
    err = ""
    if not py_ok:
        err = (
            "WSL 内未找到 Python 3.10+"
            "（注意：Windows 本机安装的 Python 不会直接共享给 WSL，需在 WSL 内安装）。"
        )
    elif not ad_path and not has_venv:
        err = "缺少 python3-venv 模块，请先在 WSL 内安装 python3-venv。"
    return WslEnvStatus(
        distro=distro,
        python_ok=py_ok,
        python_version=py_ver,
        python_path=py_path,
        has_venv_module=has_venv,
        has_git=has_git,
        autodeme_path=ad_path,
        error=err,
    )


def probe_wsl_env(distro: str) -> WslEnvStatus:
    """在指定 WSL 发行版内执行只读环境探测（Python 3.10+ / venv / git / autodeme）。"""
    if not sys.platform.startswith("win"):
        return WslEnvStatus(distro=distro, error="当前系统非 Windows，无法探测 WSL。")
    probe_script = (
        _WSL_FIND_PYTHON_SNIPPET
        + "\n"
        + "GIT=$(command -v git >/dev/null 2>&1 && echo 1 || echo 0)\n"
        + 'AD=""\n'
        + 'if [ -x "$HOME/.local/share/autodeme-wsl/runtime/bin/autodeme" ]; then\n'
        + '  AD="$HOME/.local/share/autodeme-wsl/runtime/bin/autodeme"\n'
        + 'elif [ -x "$HOME/.local/share/autodeme-wsl/.venv/bin/autodeme" ]; then\n'
        + '  AD="$HOME/.local/share/autodeme-wsl/.venv/bin/autodeme"\n'
        + "else\n"
        + "  AD=$(command -v autodeme 2>/dev/null || true)\n"
        + "fi\n"
        + 'echo "PY_PATH=$PY"\n'
        + 'echo "PY_VER=$PY_VER"\n'
        + 'echo "PY_OK=$PY_OK"\n'
        + 'echo "HAS_VENV=$HAS_VENV"\n'
        + 'echo "HAS_GIT=$GIT"\n'
        + 'echo "AUTODEME_PATH=$AD"\n'
    )
    cmd = ["wsl.exe"]
    if distro.strip():
        cmd.extend(["-d", distro.strip()])
    # 通过 stdin 传给 `bash -s`，彻底规避 Windows argv 引号转义导致的探测失败
    cmd.extend(["--", "bash", "-s"])
    try:
        proc = subprocess.run(
            cmd,
            input=probe_script.replace("\r\n", "\n").encode("utf-8"),
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return WslEnvStatus(distro=distro, error=f"探测 WSL 失败: {exc}")
    if proc.returncode != 0:
        err_txt = decode_wsl_output(proc.stderr).strip() or f"exit={proc.returncode}"
        return WslEnvStatus(distro=distro, error=f"WSL 探测异常: {err_txt}")
    return parse_wsl_probe_output(distro, decode_wsl_output(proc.stdout))


def build_wsl_setup_script(
    mode: Literal["online", "offline"] = "online",
    *,
    bundle_win_path: str = "",
    package_spec: str = "autodeme",
) -> str:
    """生成 WSL2 确定性初始化脚本（离线模式为自包含运行时，零依赖宿主 Python，严禁 sudo）。"""
    if mode == "offline":
        wsl_bundle = windows_to_wsl_path(bundle_win_path)
        if not wsl_bundle:
            raise ValueError("离线安装必须指定 WSL 离线包路径")
        q_bundle = shlex.quote(wsl_bundle)
        runtime_bin = "$HOME/.local/share/autodeme-wsl/runtime/bin/autodeme"
        return (
            "set -euo pipefail\n"
            'echo "[STEP 1/3] 准备 WSL2 自包含运行时目录..."\n'
            'mkdir -p "$HOME/.local/share/autodeme-wsl"\n'
            'rm -rf "$HOME/.local/share/autodeme-wsl/runtime"\n'
            'echo "[STEP 2/3] 解压自包含 Python 3.12 + autodeme 运行时..."\n'
            f'tar -xzf {q_bundle} -C "$HOME/.local/share/autodeme-wsl"\n'
            f'chmod 755 "{runtime_bin}"\n'
            'echo "[STEP 3/3] 执行冒烟核验..."\n'
            f'"{runtime_bin}" --help >/dev/null\n'
            'echo "[DONE] WSL2 自包含运行时初始化完成"\n'
        )

    venv_dir = "$HOME/.local/share/autodeme-wsl/.venv"
    q_pkg = shlex.quote(package_spec.strip() or "autodeme")
    return (
        "set -euo pipefail\n"
        'echo "[STEP 1/4] 检查 WSL2 Python 3.10+ 与 venv..."\n' + _WSL_FIND_PYTHON_SNIPPET + "\n"
        '[ "$PY_OK" = "1" ] && [ -n "$PY" ] || '
        "{ echo 'ERROR: WSL 内未找到 Python 3.10+' >&2; exit 2; }\n"
        '[ "$HAS_VENV" = "1" ] || '
        "{ echo 'ERROR: 缺少 python3-venv 模块' >&2; exit 2; }\n"
        'echo "使用 Python: $PY ($PY_VER)"\n'
        'echo "[STEP 2/4] 创建隔离虚拟环境..."\n'
        'mkdir -p "$HOME/.local/share/autodeme-wsl"\n'
        f'if [ ! -x "{venv_dir}/bin/python" ]; then "$PY" -m venv "{venv_dir}"; fi\n'
        'echo "[STEP 3/4] 在线安装 autodeme 与 codebuddy-agent-sdk..."\n'
        f'"{venv_dir}/bin/pip" install --upgrade pip\n'
        f'"{venv_dir}/bin/pip" install --upgrade {q_pkg}\n'
        'echo "[STEP 4/4] 执行冒烟核验..."\n'
        f'"{venv_dir}/bin/autodeme" --help >/dev/null\n'
        'echo "[DONE] WSL2 运行时初始化完成"\n'
    )


def setup_wsl_backend(
    distro: str,
    *,
    mode: Literal["online", "offline"] = "online",
    bundle_win_path: str = "",
    package_spec: str = "autodeme",
    log_file: Path | None = None,
) -> tuple[bool, str]:
    """在指定 WSL 发行版内执行初始化脚本，返回 `(是否成功, 日志摘要)`。"""
    script = build_wsl_setup_script(
        mode=mode,
        bundle_win_path=bundle_win_path,
        package_spec=package_spec,
    )
    cmd = ["wsl.exe"]
    if distro.strip():
        cmd.extend(["-d", distro.strip()])
    cmd.extend(["--", "bash", "-s"])
    try:
        proc = subprocess.run(
            cmd,
            input=script.replace("\r\n", "\n").encode("utf-8"),
            capture_output=True,
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"执行 WSL 初始化失败: {exc}"
    out = (decode_wsl_output(proc.stdout) + "\n" + decode_wsl_output(proc.stderr)).strip()
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(out + "\n", encoding="utf-8")
    return proc.returncode == 0, out


def build_wsl_launch_command(
    distro: str,
    port: int,
    *,
    python_bin: str = "",
) -> list[str]:
    """构造在 WSL 内仅绑定 127.0.0.1 的 autodeme 启动命令。"""
    safe_port = int(port)
    if safe_port <= 0 or safe_port > 65535:
        raise ValueError(f"无效端口: {port}")
    py_expr = (
        shlex.quote(python_bin.strip())
        if python_bin.strip()
        else "$(command -v autodeme >/dev/null 2>&1 && echo autodeme || echo python3)"
    )
    if python_bin.strip():
        inner = f"{py_expr} -m autodeme.cli ui --host 127.0.0.1 --port {safe_port} --no-show"
    else:
        inner = (
            'if [ -x "$HOME/.local/share/autodeme-wsl/runtime/bin/autodeme" ]; then '
            'exec "$HOME/.local/share/autodeme-wsl/runtime/bin/autodeme" ui '
            f"--host 127.0.0.1 --port {safe_port} --no-show; "
            'elif [ -x "$HOME/.local/share/autodeme-wsl/.venv/bin/autodeme" ]; then '
            'exec "$HOME/.local/share/autodeme-wsl/.venv/bin/autodeme" ui '
            f"--host 127.0.0.1 --port {safe_port} --no-show; "
            "elif command -v autodeme >/dev/null 2>&1; then "
            f"exec autodeme ui --host 127.0.0.1 --port {safe_port} --no-show; "
            "else "
            "echo 'autodeme not found in WSL' >&2; exit 127; "
            "fi"
        )
    cmd = ["wsl.exe"]
    if distro.strip():
        cmd.extend(["-d", distro.strip()])
    cmd.extend(["--", "bash", "-lc", inner])
    return cmd


def wait_for_loopback_ready(port: int, *, timeout: float = 25.0, interval: float = 0.25) -> bool:
    """轮询本机 127.0.0.1:<port> 直到可连接或超时。"""
    deadline = time.monotonic() + max(timeout, 0.5)
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=0.5):
                return True
        except OSError:
            time.sleep(interval)
    return False


class WslBackendProcess:
    """托管由 Windows 桌面外壳拉起的 WSL2 后端子进程。"""

    def __init__(
        self,
        *,
        distro: str,
        port: int,
        log_file: Path,
        python_bin: str = "",
    ) -> None:
        self.distro = distro
        self.port = int(port)
        self.log_file = Path(log_file)
        self.python_bin = python_bin
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_fh = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, *, timeout: float = 25.0) -> bool:
        cmd = build_wsl_launch_command(
            self.distro,
            self.port,
            python_bin=self.python_bin,
        )
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        self._log_fh = open(self.log_file, "ab")  # noqa: SIM115
        logger.info("正在启动 WSL 后端: %s", cmd)
        self._proc = subprocess.Popen(
            cmd,
            stdout=self._log_fh,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        atexit.register(self.stop)
        ready = wait_for_loopback_ready(self.port, timeout=timeout)
        if not ready:
            logger.error("WSL 后端在 %.1fs 内未就绪 (port=%d)", timeout, self.port)
            self.stop()
            return False
        logger.info("WSL 后端已就绪: %s (distro=%s)", self.url, self.distro or "default")
        return True

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        fh = self._log_fh
        self._log_fh = None
        if fh is not None:
            try:
                fh.close()
            except Exception:
                pass
