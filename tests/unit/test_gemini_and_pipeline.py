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

    assert resolve_provider_model_id("google", "", "weak") == "gemini-2.5-flash"
    assert resolve_provider_model_id("google", None, "strong") == "gemini-2.5-pro"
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
        assert seen_models == ["gemini-2.5-pro"]
    finally:
        await pm.aclose()
