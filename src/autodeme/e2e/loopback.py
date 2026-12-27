"""网络可见性策略与 Loopback Gate：默认严格禁止局域网可见，开发测试可显式开启 lan_allowed。"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import sys
from enum import StrEnum
from typing import Any

DEFAULT_LOOPBACK_HOST = "127.0.0.1"
LOOPBACK_HOSTNAMES: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


class NetworkExposurePolicy(StrEnum):
    """本机启动服务的网络可见性策略。"""

    LOOPBACK_ONLY = "loopback_only"  # 默认：严禁对局域网可见（生产/企业内网红线）
    LAN_ALLOWED = "lan_allowed"  # 仅开发/测试显式开启（真机/局域网联调）


class LoopbackViolationError(ValueError):
    """违反 loopback_only 网络可见性策略时抛出（失败不静默）。"""


def _strip_host_brackets_and_zone(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("[") and "]" in host:
        host = host[1 : host.index("]")]
    if "%" in host:
        host = host.split("%", 1)[0]
    return host.strip()


def is_loopback_host(host: str) -> bool:
    """判断给定主机/IP 字符串是否严格属于本机回环地址。"""
    cleaned = _strip_host_brackets_and_zone(host)
    if not cleaned or cleaned in {"*", "0.0.0.0", "::"}:
        return False
    if cleaned.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def validate_bind_host(
    host: str,
    *,
    policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY,
) -> str:
    """校验服务绑定地址：loopback_only 下硬拒绝 0.0.0.0 / :: / * / 局域网 IP。"""
    cleaned = (host or "").strip() or DEFAULT_LOOPBACK_HOST
    if policy == NetworkExposurePolicy.LAN_ALLOWED:
        return cleaned
    if not is_loopback_host(cleaned):
        raise LoopbackViolationError(
            f"当前网络策略为 {policy.value}，拒绝绑定非本机回环地址: {cleaned!r}"
            "（仅允许 127.0.0.1 / ::1 / localhost；如确需局域网联调请显式开启 --allow-lan "
            "或 network_policy='lan_allowed'）"
        )
    return cleaned


_DANGEROUS_HOST_FLAGS = re.compile(
    r"(?:--host|--bind|--address|-H)\s*[=\s]\s*(?:0\.0\.0\.0|::|\*)",
    re.IGNORECASE,
)
_BARE_VITE_HOST = re.compile(
    r"\bvite(?:\s+preview)?\b[^;&|]*--host(?=\s|$|[;&|])(?!\s*(?:=|\s)\s*['\"]?(?:127\.0\.0\.1|localhost|::1))",
    re.IGNORECASE,
)
_DOCKER_UNBOUND_PORT = re.compile(
    r"(?:-p|--publish)\s+['\"]?(?!127\.0\.0\.1:|\[::1\]:)(\d+:\d+|\d+)",
    re.IGNORECASE,
)


def audit_command_exposure(
    command: str,
    *,
    policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY,
) -> tuple[bool, list[str]]:
    """启动前静态审计命令中是否存在明显暴露到局域网的参数。"""
    if policy == NetworkExposurePolicy.LAN_ALLOWED:
        return True, []
    raw = (command or "").strip()
    if not raw:
        return True, []
    issues: list[str] = []
    if _DANGEROUS_HOST_FLAGS.search(raw):
        issues.append("命令包含通配监听参数（0.0.0.0 / :: / *）")
    if _BARE_VITE_HOST.search(raw):
        issues.append("检测到裸 `vite --host`（默认暴露局域网），请改为 `--host 127.0.0.1`")
    if _DOCKER_UNBOUND_PORT.search(raw):
        issues.append("检测到未限定 `127.0.0.1:` 前缀的 Docker 端口映射（默认暴露 0.0.0.0）")
    return len(issues) == 0, issues


def audit_docker_compose_ports(
    compose_config: dict[str, Any],
    *,
    policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY,
) -> tuple[bool, list[str]]:
    """审计 `docker compose config --format json` 展开结果中的所有端口映射。"""
    if policy == NetworkExposurePolicy.LAN_ALLOWED:
        return True, []
    issues: list[str] = []
    services = compose_config.get("services") or {}
    if not isinstance(services, dict):
        return True, []
    for svc_name, svc_cfg in services.items():
        if not isinstance(svc_cfg, dict):
            continue
        for port_entry in svc_cfg.get("ports") or []:
            if isinstance(port_entry, str):
                parts = port_entry.split(":")
                if len(parts) < 3 or not is_loopback_host(parts[0]):
                    issues.append(
                        f"service `{svc_name}` 端口 `{port_entry}` 未绑定回环地址"
                        "（请改为 `127.0.0.1::<container_port>`）"
                    )
            elif isinstance(port_entry, dict):
                host_ip = str(port_entry.get("host_ip") or "").strip()
                published = port_entry.get("published")
                if not host_ip or not is_loopback_host(host_ip):
                    issues.append(
                        f"service `{svc_name}` 端口 published={published!r} "
                        f"host_ip={host_ip or '(空 -> 0.0.0.0)'!r} 非回环地址"
                    )
    return len(issues) == 0, issues


def _split_addr_port(endpoint: str) -> tuple[str, int] | None:
    text = endpoint.strip()
    if text.endswith("(LISTEN)"):
        text = text[: -len("(LISTEN)")].strip()
    if text.startswith("[") and "]:" in text:
        host_part, port_part = text[1:].rsplit("]:", 1)
    elif ":" in text:
        host_part, port_part = text.rsplit(":", 1)
    else:
        return None
    if not port_part.isdigit():
        return None
    return host_part.strip(), int(port_part)


def parse_lsof_listeners(output: str) -> list[tuple[str, int]]:
    """解析 macOS `lsof -nP -iTCP -sTCP:LISTEN` 输出中的 (host, port)。"""
    results: list[tuple[str, int]] = []
    for line in output.splitlines():
        parts = line.split()
        if not parts or parts[0] == "COMMAND":
            continue
        candidate = parts[-2] if parts[-1] == "(LISTEN)" and len(parts) >= 2 else parts[-1]
        parsed = _split_addr_port(candidate)
        if parsed is not None:
            results.append(parsed)
    return results


def parse_ss_listeners(output: str) -> list[tuple[str, int]]:
    """解析 Linux `ss -tlnH` 输出中的 (host, port)。"""
    results: list[tuple[str, int]] = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        parsed = _split_addr_port(parts[3])
        if parsed is not None:
            results.append(parsed)
    return results


def parse_netstat_listeners(output: str) -> list[tuple[str, int]]:
    """解析 Windows `netstat -ano -p TCP` 输出中的 LISTENING (host, port)。"""
    results: list[tuple[str, int]] = []
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        parsed = _split_addr_port(parts[1])
        if parsed is not None:
            results.append(parsed)
    return results


def list_tcp_listeners() -> list[tuple[str, int]]:
    """调用当前操作系统自带工具枚举本机全部 TCP LISTEN 地址与端口。"""
    if sys.platform == "darwin":
        proc = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return parse_lsof_listeners(proc.stdout)
    if sys.platform.startswith("linux"):
        proc = subprocess.run(
            ["ss", "-tlnH"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return parse_ss_listeners(proc.stdout)
    if sys.platform == "win32":
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return parse_netstat_listeners(proc.stdout)
    return []


def verify_ports_loopback_only(
    ports: list[int] | set[int],
    *,
    policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY,
    listeners: list[tuple[str, int]] | None = None,
) -> tuple[bool, list[str]]:
    """启动后确定性 Loopback Gate：校验目标端口的真实 LISTEN 地址均属回环地址。"""
    if policy == NetworkExposurePolicy.LAN_ALLOWED or not ports:
        return True, []
    target_ports = set(int(p) for p in ports)
    observed = listeners if listeners is not None else list_tcp_listeners()
    violations: list[str] = []
    for host, port in observed:
        if port in target_ports and not is_loopback_host(host):
            violations.append(f"端口 {port} 违规监听在非回环地址 `{host}`（局域网可见风险）")
    return len(violations) == 0, violations
