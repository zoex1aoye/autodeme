"""端点可用模型目录服务单元测试。"""

from __future__ import annotations

import os

import pytest

from autodeme.sdk_adapter import model_catalog
from autodeme.sdk_adapter.model_catalog import (
    DEFAULT_MODEL_CACHE_TTL_SECONDS,
    ModelCatalogService,
    ModelOption,
    _build_safe_env,
    _dedupe_models,
)


def _sample_models(prefix: str = "m") -> list[ModelOption]:
    return [
        ModelOption(model_id=f"{prefix}-1", name=f"Model {prefix} 1", description="desc 1"),
        ModelOption(model_id=f"{prefix}-2", name=f"Model {prefix} 2"),
    ]


async def test_cache_hit_within_ttl_skips_fetcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """10 分钟 TTL 内重复查询命中缓存，不会再次调用 fetcher。"""
    now = 1_000.0
    monkeypatch.setattr(model_catalog.time, "time", lambda: now)

    calls = 0

    async def fake_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        nonlocal calls
        calls += 1
        return _sample_models("ep")

    service = ModelCatalogService(fetcher=fake_fetcher)

    first = await service.list_models("ep-a")
    assert first.source == "live"
    assert [m.model_id for m in first.models] == ["ep-1", "ep-2"]
    assert calls == 1

    now += DEFAULT_MODEL_CACHE_TTL_SECONDS - 1.0
    second = await service.list_models("ep-a")
    assert second.source == "cache"
    assert [m.model_id for m in second.models] == ["ep-1", "ep-2"]
    assert calls == 1


async def test_force_refresh_bypasses_cache_and_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    """force_refresh=True 会强制跳过缓存并用新结果更新缓存。"""
    now = 2_000.0
    monkeypatch.setattr(model_catalog.time, "time", lambda: now)

    round_num = 0

    async def fake_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        nonlocal round_num
        round_num += 1
        return _sample_models(f"r{round_num}")

    service = ModelCatalogService(fetcher=fake_fetcher)

    first = await service.list_models("ep-a")
    assert first.source == "live"
    assert first.models[0].model_id == "r1-1"

    now += 10.0
    refreshed = await service.list_models("ep-a", force_refresh=True)
    assert refreshed.source == "live"
    assert refreshed.models[0].model_id == "r2-1"
    assert round_num == 2

    cached = await service.list_models("ep-a")
    assert cached.source == "cache"
    assert cached.models[0].model_id == "r2-1"
    assert round_num == 2


async def test_ttl_expiration_triggers_fresh_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """TTL 过期后重新触发 fetcher 探测。"""
    now = 3_000.0
    monkeypatch.setattr(model_catalog.time, "time", lambda: now)

    calls = 0

    async def fake_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        nonlocal calls
        calls += 1
        return _sample_models(f"v{calls}")

    service = ModelCatalogService(ttl_seconds=60.0, fetcher=fake_fetcher)

    first = await service.list_models("ep-a")
    assert first.source == "live"
    assert first.models[0].model_id == "v1-1"

    now += 60.0
    second = await service.list_models("ep-a")
    assert second.source == "live"
    assert second.models[0].model_id == "v2-1"
    assert calls == 2


async def test_separate_endpoint_caches_are_isolated() -> None:
    """不同 endpoint_id 的缓存彼此隔离。"""
    calls: list[str] = []

    async def fake_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        tag = (env or {}).get("TAG", "default")
        calls.append(tag)
        return _sample_models(tag)

    service = ModelCatalogService(fetcher=fake_fetcher)

    a1 = await service.list_models("ep-a", env_overrides={"TAG": "alpha"})
    b1 = await service.list_models("ep-b", env_overrides={"TAG": "beta"})
    a2 = await service.list_models("ep-a", env_overrides={"TAG": "alpha"})
    b2 = await service.list_models("ep-b", env_overrides={"TAG": "beta"})

    assert a1.source == "live" and a1.models[0].model_id == "alpha-1"
    assert b1.source == "live" and b1.models[0].model_id == "beta-1"
    assert a2.source == "cache" and a2.models[0].model_id == "alpha-1"
    assert b2.source == "cache" and b2.models[0].model_id == "beta-1"
    assert calls == ["alpha", "beta"]


async def test_fetcher_failure_falls_back_without_leaking_secrets() -> None:
    """探测异常时优雅降级为 fallback_model + auto，且绝不泄露敏感环境变量值。"""
    secret_key = "sk-super-secret-value-12345"
    secret_token = "tok-hidden-98765"

    async def failing_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        raise RuntimeError(f"401 unauthorized with key={secret_key} token={secret_token}")

    service = ModelCatalogService(fetcher=failing_fetcher)
    result = await service.list_models(
        "ep-fail",
        env_overrides={
            "CODEBUDDY_API_KEY": secret_key,
            "CODEBUDDY_AUTH_TOKEN": secret_token,
        },
        fallback_model="hy4",
    )

    assert result.source == "fallback"
    assert [m.model_id for m in result.models] == ["hy4", "auto"]
    assert result.error is not None
    assert secret_key not in result.error
    assert secret_token not in result.error
    assert "***" in result.error


async def test_fetcher_failure_does_not_overwrite_valid_cache() -> None:
    """已有有效缓存时，force_refresh 失败返回 fallback 但不覆盖旧缓存。"""
    should_fail = False

    async def flaky_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        if should_fail:
            raise TimeoutError("probe timeout")
        return _sample_models("ok")

    service = ModelCatalogService(fetcher=flaky_fetcher)
    live = await service.list_models("ep-a")
    assert live.source == "live"

    should_fail = True
    failed = await service.list_models("ep-a", force_refresh=True, fallback_model="auto")
    assert failed.source == "fallback"
    assert [m.model_id for m in failed.models] == ["auto"]
    assert failed.error is not None

    still_cached = await service.list_models("ep-a")
    assert still_cached.source == "cache"
    assert still_cached.models[0].model_id == "ok-1"


async def test_invalidate_clears_single_or_all_entries() -> None:
    """invalidate() 支持清除单个端点或全部端点的缓存。"""
    calls = 0

    async def fake_fetcher(env: dict[str, str] | None) -> list[ModelOption]:
        nonlocal calls
        calls += 1
        return _sample_models(f"c{calls}")

    service = ModelCatalogService(fetcher=fake_fetcher)
    await service.list_models("ep-a")
    await service.list_models("ep-b")
    assert calls == 2

    service.invalidate("ep-a")
    a_after = await service.list_models("ep-a")
    b_after = await service.list_models("ep-b")
    assert a_after.source == "live"
    assert b_after.source == "cache"
    assert calls == 3

    service.invalidate()
    a_all = await service.list_models("ep-a")
    b_all = await service.list_models("ep-b")
    assert a_all.source == "live"
    assert b_all.source == "live"
    assert calls == 5


def test_build_safe_env_strips_auth_token_when_api_key_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """显式传入非空 CODEBUDDY_API_KEY 时，移除 CODEBUDDY_AUTH_TOKEN 避免账号混用。"""
    monkeypatch.setenv("CODEBUDDY_AUTH_TOKEN", "existing-token")
    env = _build_safe_env({"CODEBUDDY_API_KEY": "explicit-key"})
    assert env["CODEBUDDY_API_KEY"] == "explicit-key"
    assert "CODEBUDDY_AUTH_TOKEN" not in env
    assert os.environ["CODEBUDDY_AUTH_TOKEN"] == "existing-token"


def test_dedupe_models_preserves_order() -> None:
    """去重按 model_id 保留首次出现的条目顺序。"""
    items = [
        ModelOption(model_id="auto", name="Auto"),
        ModelOption(model_id="hy4", name="HY4"),
        ModelOption(model_id="auto", name="Auto Duplicate"),
        ModelOption(model_id="   ", name="Empty"),
    ]
    deduped = _dedupe_models(items)
    assert [m.model_id for m in deduped] == ["auto", "hy4"]
    assert deduped[0].name == "Auto"
