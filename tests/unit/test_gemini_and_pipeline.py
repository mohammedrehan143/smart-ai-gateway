"""Unit tests for Gemini strong model support and LLM communication pipeline hardening."""

from __future__ import annotations

import json
import httpx
import pytest

from agents.provider_manager import ProviderManager
from app.core.errors import ProviderAuthError
from app.core.rate_cards import default_rate_catalog
from app.domain.registry import registry
from app.providers.resolver import DynamicProviderAdapter, RealAgentAdapter


def test_gemini_strong_models_registered_with_rate_cards():
    for alias, expected_tier in (
        ("gemini-2.5-pro", "strong"),
        ("gemini-1.5-pro", "strong"),
        ("gemini-2.5-flash", "cheap"),
        ("gemini-2.0-flash", "cheap"),
        ("gemini-1.5-flash", "cheap"),
    ):
        meta = registry.get_model(alias)
        assert meta is not None, f"{alias} missing from ModelRegistry"
        assert meta.provider == "google"
        assert meta.tier == expected_tier

        rc = default_rate_catalog.get_rate(alias)
        assert rc is not None, f"{alias} missing from RateCardCatalog"
        assert rc.provider == "google"


def test_resolver_supports_gemini_strong_via_env_and_provider_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyLiveGeminiKey123456")

    resolver = DynamicProviderAdapter()
    adapter = resolver._resolve_adapter("gemini-2.5-pro", user_id="test_gemini_env_user")
    assert isinstance(adapter, RealAgentAdapter)
    assert adapter.provider_name == "google"
    assert adapter._model_id == "gemini-2.5-pro"
    assert "generativelanguage.googleapis.com" in (adapter._base_url or "")


def test_reasoning_effort_gating():
    assert ProviderManager._supports_reasoning_effort("google", "gemini-2.5-pro") is True
    assert ProviderManager._supports_reasoning_effort("google", "gemini-1.5-pro") is False
    assert ProviderManager._supports_reasoning_effort("google", "gemini-2.0-flash") is False
    assert ProviderManager._supports_reasoning_effort("openai", "gpt-4o") is False
    assert ProviderManager._supports_reasoning_effort("openai", "o3-mini") is True


def test_extract_message_content_handles_string_and_list():
    assert ProviderManager._extract_message_content({"content": "hello"}) == "hello"
    assert (
        ProviderManager._extract_message_content(
            {"content": [{"type": "text", "text": "part1 "}, {"type": "text", "text": "part2"}]}
        )
        == "part1 part2"
    )
    assert ProviderManager._extract_message_content({"content": None}) == ""


@pytest.mark.asyncio
async def test_provider_manager_recovers_from_400_reasoning_effort():
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if "reasoning_effort" in body:
            return httpx.Response(
                400,
                json={"error": {"message": "Unknown field: reasoning_effort"}},
            )
        return httpx.Response(
            200,
            json={
                "id": "resp_1",
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await pm._execute_single_attempt(
            provider="google",
            api_key="AIzaSyTestKey123456",
            model_id="gemini-2.5-pro",
            messages=[{"role": "user", "content": "hi"}],
            reasoning_effort="high",
        )
        assert res.content == "ok"
        assert len(calls) == 2
        assert "reasoning_effort" in calls[0]
        assert "reasoning_effort" not in calls[1]
    finally:
        await pm.aclose()


@pytest.mark.asyncio
async def test_stream_execute_reads_error_body_without_response_not_read():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid Gemini API key"}})

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderAuthError, match="Invalid Gemini API key"):
            async for _ in pm.stream_execute(
                provider="google",
                api_key="bad_key",
                model_id="gemini-2.5-pro",
                messages=[{"role": "user", "content": "hi"}],
            ):
                pass
    finally:
        await pm.aclose()


@pytest.mark.asyncio
async def test_gemini_default_model_resolution_when_omitted():
    from agents.provider_manager import resolve_provider_model_id

    assert resolve_provider_model_id("google", "", "weak") == "gemini-3.8-flash"
    assert resolve_provider_model_id("google", None, "strong") == "gemini-3.8-flash"
    assert resolve_provider_model_id("gemini", "models/gemini-2.5-flash") == "gemini-2.5-flash"

    seen_models = []

    async def handler(request: httpx.Request) -> httpx.Response:
        import json

        payload = json.loads(request.content.decode("utf-8"))
        seen_models.append(payload["model"])
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await pm.test_connection(provider="google", api_key="AIzaSyTestKey123", model_id="", agent_type="strong")
        assert res["success"] is True
        assert seen_models == ["gemini-3.8-flash"]
    finally:
        await pm.aclose()


def test_configurable_timeout_defaults():
    from app.core.config import settings

    assert settings.REQUEST_TIMEOUT_SECONDS == 60.0
    assert settings.COMPLEX_REQUEST_TIMEOUT_SECONDS == 120.0
    assert settings.ORCHESTRATION_TIMEOUT_SECONDS == 180.0
    assert settings.HEALTH_CHECK_TIMEOUT_SECONDS == 10.0
    assert settings.get_provider_timeout("google") == 60.0
    assert settings.get_provider_timeout("google", is_complex=True) == 120.0


@pytest.mark.asyncio
async def test_google_timeout_retry_and_non_retryable_errors():
    from app.core.errors import InvalidRequestError, RequestTimeoutError

    # 1. HTTP 408 timeout -> retried and recovers on 2nd attempt
    attempts = {"count": 0}

    async def timeout_then_ok(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(408, json={"error": {"message": "Request timeout"}})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "Recovered from 408"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(timeout_then_ok))
    try:
        res = await pm.execute(
            provider="google",
            api_key="AIzaSyTest",
            model_id="gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
            max_attempts=2,
        )
        assert res.content == "Recovered from 408"
        assert attempts["count"] == 2
    finally:
        await pm.aclose()

    # 2. HTTP 404 invalid model -> NOT retried
    bad_attempts = {"count": 0}

    async def invalid_model_handler(request: httpx.Request) -> httpx.Response:
        if "/chat/completions" in request.url.path:
            bad_attempts["count"] += 1
        return httpx.Response(404, json={"error": {"message": "Model not found"}})

    pm2 = ProviderManager()
    pm2._client = httpx.AsyncClient(transport=httpx.MockTransport(invalid_model_handler))
    try:
        with pytest.raises(InvalidRequestError):
            await pm2.execute(
                provider="google",
                api_key="AIzaSyTest",
                model_id="gemini-nonexistent",
                messages=[{"role": "user", "content": "hi"}],
                max_attempts=3,
            )
        assert bad_attempts["count"] == 1
    finally:
        await pm2.aclose()

    # 3. httpx.ReadTimeout -> raises RequestTimeoutError after retries
    rt_attempts = {"count": 0}

    async def read_timeout_handler(request: httpx.Request) -> httpx.Response:
        rt_attempts["count"] += 1
        raise httpx.ReadTimeout("Simulated read timeout")

    pm3 = ProviderManager()
    pm3._client = httpx.AsyncClient(transport=httpx.MockTransport(read_timeout_handler))
    try:
        with pytest.raises(RequestTimeoutError, match="timed out"):
            await pm3.execute(
                provider="google",
                api_key="AIzaSyTest",
                model_id="gemini-2.5-pro",
                messages=[{"role": "user", "content": "long prompt"}],
                timeout_seconds=0.5,
                max_attempts=2,
            )
        assert rt_attempts["count"] == 2
    finally:
        await pm3.aclose()


@pytest.mark.asyncio
async def test_google_streaming_and_partial_output_on_interruption():
    class PartialStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
            yield b'data: {"choices":[{"delta":{"content":"Gemini"}}]}\n\n'
            raise httpx.ReadTimeout("Stream read timeout after partial output")

    async def stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=PartialStream(), headers={"content-type": "text/event-stream"})

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(stream_handler))
    chunks = []
    try:
        async for ch in pm.stream_execute(
            provider="google",
            api_key="AIzaSyTest",
            model_id="gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
        ):
            text = ch.get("choices", [{}])[0].get("delta", {}).get("content", "")
            if text:
                chunks.append(text)
    finally:
        await pm.aclose()

    combined = "".join(chunks)
    assert "Hello Gemini" in combined
    assert "partial output preserved" in combined


@pytest.mark.asyncio
async def test_gemini_list_models_discovery_caching_and_recovery():
    from agents.provider_manager import (
        GEMINI_API_VERSION,
        normalize_gemini_base_url,
        select_preferred_gemini_model,
    )
    from app.core.errors import InvalidRequestError

    # 1. API version normalization (never v1main)
    assert normalize_gemini_base_url("https://generativelanguage.googleapis.com/v1main", "native") == (
        f"https://generativelanguage.googleapis.com/{GEMINI_API_VERSION}"
    )
    assert normalize_gemini_base_url("https://generativelanguage.googleapis.com/v1main/openai", "openai") == (
        f"https://generativelanguage.googleapis.com/{GEMINI_API_VERSION}/openai"
    )

    # 2. gemini-3.8-flash is preferred ONLY when confirmed in ListModels
    assert select_preferred_gemini_model(["gemini-2.5-flash", "gemini-3.8-flash"], "weak") == "gemini-3.8-flash"
    assert select_preferred_gemini_model(["gemini-2.5-flash", "gemini-2.0-flash"], "weak") == "gemini-2.5-flash"

    list_calls = {"count": 0}
    chat_models_tried = []

    async def handler(request: httpx.Request) -> httpx.Response:
        import json

        # Never expose API key in URL query string
        assert "AIzaSySecretKey" not in str(request.url)

        if request.url.path.endswith("/v1beta/models"):
            assert request.headers.get("x-goog-api-key") == "AIzaSySecretKey"
            list_calls["count"] += 1
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/embedding-001",
                            "displayName": "Embedding 001",
                            "supportedGenerationMethods": ["embedContent"],
                        },
                        {
                            "name": "models/gemini-2.5-flash",
                            "displayName": "Gemini 2.5 Flash",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                        {
                            "name": "models/gemini-2.5-pro",
                            "displayName": "Gemini 2.5 Pro",
                            "supportedGenerationMethods": ["generateContent"],
                        },
                    ]
                },
            )

        payload = json.loads(request.content.decode("utf-8"))
        chat_models_tried.append(payload["model"])
        if payload["model"] == "gemini-3.1-flash":
            return httpx.Response(
                404,
                json={"error": {"message": "models/gemini-3.1-flash is not found for API version v1main"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # Discovery filters out embedContent-only models and caches result
        d1 = await pm.discover_models("google", "AIzaSySecretKey", agent_type="weak")
        assert d1["api_version"] == "v1beta"
        assert d1["model_ids"] == ["gemini-2.5-flash", "gemini-2.5-pro"]
        assert d1["preferred_model"] == "gemini-2.5-flash"
        assert d1["cached"] is False

        d2 = await pm.discover_models("google", "AIzaSySecretKey", agent_type="weak")
        assert d2["cached"] is True
        assert list_calls["count"] == 1

        # test_connection recovers from 404 on stale gemini-3.1-flash by refreshing ListModels
        probe = await pm.test_connection(
            provider="google",
            api_key="AIzaSySecretKey",
            model_id="gemini-3.1-flash",
            agent_type="weak",
        )
        assert probe["success"] is True
        assert probe["model_id"] == "gemini-2.5-flash"
        assert chat_models_tried == ["gemini-3.1-flash", "gemini-2.5-flash"]
        assert list_calls["count"] == 2
    finally:
        await pm.aclose()

    # 3. Empty generateContent models raises meaningful error
    async def empty_models_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"models": [{"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]}]},
        )

    pm_empty = ProviderManager()
    pm_empty._client = httpx.AsyncClient(transport=httpx.MockTransport(empty_models_handler))
    try:
        with pytest.raises(InvalidRequestError, match="No Gemini models supporting generateContent"):
            await pm_empty.discover_models("google", "AIzaSySecretKey")
    finally:
        await pm_empty.aclose()


@pytest.mark.asyncio
async def test_gemini_api_key_sanitization_and_auth_error_mapping():
    from app.providers.resolver import _is_real_key

    assert _is_real_key("PRESERVE_EXISTING") is False
    assert _is_real_key("AIza...1234") is False
    assert _is_real_key("AIzaSyRealKeyExample123456") is True

    seen_headers = {}

    async def ok_handler(request: httpx.Request) -> httpx.Response:
        seen_headers["auth"] = request.headers.get("authorization")
        seen_headers["goog"] = request.headers.get("x-goog-api-key")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(ok_handler))
    try:
        # Quoted + Bearer-prefixed key is cleaned before sending to Google
        res = await pm.execute(
            provider="google",
            api_key='  "Bearer AIzaSyRealKeyExample123456"  ',
            model_id="gemini-2.5-flash",
            messages=[{"role": "user", "content": "hi"}],
        )
        assert res.content == "hello"
        assert seen_headers["auth"] == "Bearer AIzaSyRealKeyExample123456"
        assert seen_headers["goog"] == "AIzaSyRealKeyExample123456"

        # Wrong-provider key or PRESERVE_EXISTING fails fast with ProviderAuthError
        with pytest.raises(ProviderAuthError, match="Invalid or missing Google Gemini API key"):
            await pm.execute(
                provider="google",
                api_key="gsk_wrong_provider_key",
                model_id="gemini-2.5-flash",
                messages=[{"role": "user", "content": "hi"}],
            )
    finally:
        await pm.aclose()

    # Google 400 "Please pass a valid API key" maps to ProviderAuthError (not retried)
    attempts = {"count": 0}

    async def invalid_key_400(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(
            400,
            json={"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}},
        )

    pm2 = ProviderManager()
    pm2._client = httpx.AsyncClient(transport=httpx.MockTransport(invalid_key_400))
    try:
        with pytest.raises(ProviderAuthError, match="Please pass a valid API key"):
            await pm2.execute(
                provider="google",
                api_key="AIzaSyBadKey",
                model_id="gemini-2.5-flash",
                messages=[{"role": "user", "content": "hi"}],
                max_attempts=3,
            )
        assert attempts["count"] == 1
    finally:
        await pm2.aclose()


@pytest.mark.asyncio
async def test_gemini_execute_auto_recovers_from_retired_25_pro_404():
    seen_models = []

    async def handler(request: httpx.Request) -> httpx.Response:
        import json

        if request.url.path.endswith("/v1beta/models"):
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-3.8-flash",
                            "displayName": "Gemini 3.8 Flash",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                },
            )

        payload = json.loads(request.content.decode("utf-8"))
        seen_models.append(payload["model"])
        if payload["model"] == "gemini-2.5-pro":
            return httpx.Response(
                404,
                json={
                    "error": {
                        "code": 404,
                        "message": "This model models/gemini-2.5-pro is no longer available to new users.",
                        "status": "NOT_FOUND",
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "def binary_search(arr, x): ..."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await pm.execute(
            provider="google",
            api_key="AIzaSyValidKey123",
            model_id="gemini-2.5-pro",
            messages=[{"role": "user", "content": "write a binary search program"}],
        )
        assert "binary_search" in res.content
        assert res.model == "gemini-3.8-flash"
        assert seen_models == ["gemini-2.5-pro", "gemini-3.8-flash"]
    finally:
        await pm.aclose()


@pytest.mark.asyncio
async def test_gemini_503_high_demand_falls_back_to_alternate_available_model():
    tried = []

    async def handler(request: httpx.Request) -> httpx.Response:
        import json

        if request.url.path.endswith("/v1beta/models"):
            return httpx.Response(
                200,
                json={
                    "models": [
                        {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                        {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
                    ]
                },
            )

        payload = json.loads(request.content.decode("utf-8"))
        tried.append(payload["model"])
        if payload["model"] == "gemini-3.8-flash":
            return httpx.Response(
                503,
                json={"error": {"code": 503, "message": "This model is currently experiencing high demand.", "status": "UNAVAILABLE"}},
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
            },
        )

    pm = ProviderManager()
    pm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        probe = await pm.test_connection(provider="google", api_key="AIzaSyValidKey123", model_id="", agent_type="weak")
        assert probe["success"] is True
        assert probe["model_id"] == "gemini-2.5-flash"
        assert "gemini-3.8-flash" in tried
        assert "gemini-2.5-flash" in tried
    finally:
        await pm.aclose()
