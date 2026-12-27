"""E2E 安全护栏：URL origin 白名单、高危认证路由拦截与敏感 Header/JSON 脱敏。"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

from autodeme.e2e.loopback import NetworkExposurePolicy, is_loopback_host

DEFAULT_BLOCKED_AUTH_PATHS: tuple[str, ...] = (
    "/logout",
    "/signout",
    "/password",
    "/reset-password",
    "/mfa",
    "/roles",
    "/permissions",
    "/oauth/revoke",
)

_SENSITIVE_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-access-token",
    }
)
_SENSITIVE_JSON_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "secret",
        "api_key",
        "apikey",
        "cookie",
        "set-cookie",
        "authorization",
    }
)
_BEARER_PATTERN = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_JWT_PATTERN = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


def extract_origin(url: str) -> str | None:
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}".lower()


def validate_e2e_url(
    url: str,
    *,
    allowed_origins: list[str] | set[str],
    policy: NetworkExposurePolicy = NetworkExposurePolicy.LOOPBACK_ONLY,
    blocked_paths: list[str] | tuple[str, ...] = DEFAULT_BLOCKED_AUTH_PATHS,
    method: str = "GET",
) -> tuple[bool, str]:
    """校验 E2E 浏览器/HTTP 目标 URL：限制协议、Origin 白名单与高危认证端点。"""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"}:
        return False, f"拒绝非 http/https 协议 URL: {raw!r}"
    if not parsed.hostname:
        return False, f"URL 缺少有效主机名: {raw!r}"

    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    normalized_allowed = {o.rstrip("/").lower() for o in allowed_origins if o.strip()}
    if normalized_allowed:
        if origin not in normalized_allowed:
            return False, f"拒绝访问白名单外 Origin: {origin}（允许: {sorted(normalized_allowed)}）"
    elif policy == NetworkExposurePolicy.LOOPBACK_ONLY and not is_loopback_host(parsed.hostname):
        return False, f"未配置 allowed_origins 且当前为 loopback_only，拒绝访问非回环地址: {origin}"

    path_lower = (parsed.path or "/").lower()
    for bad in blocked_paths:
        needle = bad.strip().lower()
        if needle and needle in path_lower:
            return False, f"拒绝访问高危认证/权限路由 ({needle}): {method.upper()} {parsed.path}"

    return True, raw


def redact_sensitive_text(text: str) -> str:
    """脱敏文本中的 Bearer Token 与 JWT 字符串。"""
    if not text:
        return text
    cleaned = _BEARER_PATTERN.sub(r"\1[REDACTED]", text)
    cleaned = _JWT_PATTERN.sub("[REDACTED_JWT]", cleaned)
    return cleaned


def redact_headers(headers: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """脱敏 HTTP 请求/响应头中的 Authorization / Cookie / Set-Cookie。"""
    out: dict[str, Any] = {}
    redacted = 0
    for k, v in headers.items():
        if k.lower() in _SENSITIVE_HEADER_NAMES:
            out[k] = "[REDACTED]"
            redacted += 1
        elif isinstance(v, str):
            new_v = redact_sensitive_text(v)
            if new_v != v:
                redacted += 1
            out[k] = new_v
        else:
            out[k] = v
    return out, redacted


def redact_payload(obj: Any) -> tuple[Any, int]:
    """递归脱敏 JSON/HAR 对象中的敏感键、Header 与 Bearer/JWT 值。"""
    if isinstance(obj, dict):
        count = 0
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_lower = str(k).lower()
            if key_lower in _SENSITIVE_JSON_KEYS or key_lower in _SENSITIVE_HEADER_NAMES:
                out[k] = "[REDACTED]"
                count += 1
            elif key_lower == "headers" and isinstance(v, list):
                # 兼容 HAR 规范 `headers: [{"name": "...", "value": "..."}]`
                new_list = []
                for item in v:
                    if isinstance(item, dict) and str(item.get("name", "")).lower() in (
                        _SENSITIVE_HEADER_NAMES
                    ):
                        new_list.append({**item, "value": "[REDACTED]"})
                        count += 1
                    else:
                        nv, nc = redact_payload(item)
                        new_list.append(nv)
                        count += nc
                out[k] = new_list
            else:
                nv, nc = redact_payload(v)
                out[k] = nv
                count += nc
        return out, count
    if isinstance(obj, list):
        total = 0
        out_list = []
        for item in obj:
            nv, nc = redact_payload(item)
            out_list.append(nv)
            total += nc
        return out_list, total
    if isinstance(obj, str):
        cleaned = redact_sensitive_text(obj)
        return cleaned, 1 if cleaned != obj else 0
    return obj, 0
