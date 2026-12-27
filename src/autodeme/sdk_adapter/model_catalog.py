"""端点可用模型目录探测与按端点 TTL 缓存服务。"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from typing import Literal

from pydantic import BaseModel

DEFAULT_MODEL_CACHE_TTL_SECONDS = 600.0
_MAX_ERROR_LENGTH = 240
_SECRET_ENV_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


class ModelOption(BaseModel):
    """单个可用模型的归一化描述。"""

    model_id: str
    name: str
    description: str | None = None


class ModelCatalogResult(BaseModel):
    """端点模型列表查询结果。"""

    endpoint_id: str
    models: list[ModelOption]
    source: Literal["live", "cache", "fallback"]
    fetched_at: float
    error: str | None = None


def _build_safe_env(env_overrides: dict[str, str] | None) -> dict[str, str]:
    """构建隔离的环境变量副本，避免宿主端点/Token 串扰与 API Key/Auth Token 混用。"""
    env = dict(os.environ)
    if not env_overrides:
        return env
    # 显式传入端点配置时，不继承宿主环境里的旧端点，防止误打到默认企业账号
    if "CODEBUDDY_BASE_URL" in env_overrides or "CODEBUDDY_INTERNET_ENVIRONMENT" in env_overrides:
        env.pop("CODEBUDDY_BASE_URL", None)
        env.pop("CODEBUDDY_INTERNET_ENVIRONMENT", None)
    env.update(env_overrides)
    if env_overrides.get("CODEBUDDY_API_KEY"):
        env.pop("CODEBUDDY_AUTH_TOKEN", None)
    return env


def _dedupe_models(models: list[ModelOption]) -> list[ModelOption]:
    """按 model_id 去重并保留原有顺序，过滤空 ID。"""
    seen: set[str] = set()
    result: list[ModelOption] = []
    for item in models:
        model_id = item.model_id.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        name = item.name.strip() or model_id
        result.append(
            ModelOption(
                model_id=model_id,
                name=name,
                description=item.description,
            )
        )
    return result


def _sanitize_error(error: Exception | str, env_overrides: dict[str, str] | None) -> str:
    """脱敏并截断错误摘要，绝不泄露密钥或令牌环境变量值。"""
    text = str(error).strip() or error.__class__.__name__
    if env_overrides:
        for key, value in env_overrides.items():
            if not value:
                continue
            upper_key = key.upper()
            if any(marker in upper_key for marker in _SECRET_ENV_MARKERS):
                text = text.replace(value, "***")
    if len(text) > _MAX_ERROR_LENGTH:
        text = text[: _MAX_ERROR_LENGTH - 3] + "..."
    return text


def _build_fallback_models(fallback_model: str) -> list[ModelOption]:
    """构造降级模型列表：优先回退到指定模型，不同时附加 auto。"""
    primary = (fallback_model or "auto").strip() or "auto"
    models = [ModelOption(model_id=primary, name=primary)]
    if primary != "auto":
        models.append(ModelOption(model_id="auto", name="auto"))
    return models


async def fetch_live_available_models(
    env_overrides: dict[str, str] | None = None,
    *,
    timeout_s: float = 15.0,
) -> list[ModelOption]:
    """通过 CodeBuddySDKClient 探测目标端点实时可用模型列表。"""
    from codebuddy_agent_sdk import CodeBuddyAgentOptions, CodeBuddySDKClient

    env = _build_safe_env(env_overrides)
    options = CodeBuddyAgentOptions(
        env=env,
        setting_sources=None,
        persist_session=False,
    )

    async def _query_models() -> list[ModelOption]:
        async with CodeBuddySDKClient(options) as client:
            raw_models = await client.get_available_models()
        mapped = [
            ModelOption(
                model_id=item.model_id,
                name=item.name,
                description=item.description,
            )
            for item in raw_models
        ]
        return _dedupe_models(mapped)

    return await asyncio.wait_for(_query_models(), timeout=timeout_s)


ModelFetcher = Callable[[dict[str, str] | None], Awaitable[list[ModelOption]]]


class ModelCatalogService:
    """按 endpoint_id 维护可用模型目录与 TTL 缓存。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_MODEL_CACHE_TTL_SECONDS,
        fetcher: ModelFetcher | None = None,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._fetcher: ModelFetcher = fetcher or fetch_live_available_models
        self._cache: dict[str, ModelCatalogResult] = {}

    async def list_models(
        self,
        endpoint_id: str,
        *,
        env_overrides: dict[str, str] | None = None,
        fallback_model: str = "auto",
        force_refresh: bool = False,
    ) -> ModelCatalogResult:
        """获取指定端点的可用模型；命中 TTL 时走缓存，失败时安全降级。"""
        now = time.time()
        cached = self._cache.get(endpoint_id)
        if (
            not force_refresh
            and cached is not None
            and (now - cached.fetched_at < self._ttl_seconds)
        ):
            return cached.model_copy(deep=True, update={"source": "cache"})

        try:
            raw_models = await self._fetcher(env_overrides)
            models = _dedupe_models(raw_models)
        except Exception as exc:
            return ModelCatalogResult(
                endpoint_id=endpoint_id,
                models=_build_fallback_models(fallback_model),
                source="fallback",
                fetched_at=time.time(),
                error=_sanitize_error(exc, env_overrides),
            )

        if not models:
            return ModelCatalogResult(
                endpoint_id=endpoint_id,
                models=_build_fallback_models(fallback_model),
                source="fallback",
                fetched_at=time.time(),
                error="端点未返回可用模型列表",
            )

        result = ModelCatalogResult(
            endpoint_id=endpoint_id,
            models=models,
            source="live",
            fetched_at=time.time(),
        )
        self._cache[endpoint_id] = result
        return result.model_copy(deep=True)

    def invalidate(self, endpoint_id: str | None = None) -> None:
        """清除单个端点或全部端点的模型目录缓存。"""
        if endpoint_id is None:
            self._cache.clear()
        else:
            self._cache.pop(endpoint_id, None)
