"""Tests for transient HTTP 503 handling, bounded backoff, fallback, and no duplicate file writes."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import AsyncClient

from agents.provider_manager import ProviderManager
from app.api.deps import get_orchestrator
from app.core.config import settings
from app.core.errors import InvalidRequestError, ProviderAuthError, ProviderServerError
from app.domain.circuit_breaker import CircuitBreaker, CircuitBreakerConfig, default_circuit_registry
from app.domain.entities import ChatMessage, GenerationParameters, NormalizedCompletion
from app.main import app
from app.providers.base import BaseProviderAdapter
from app.repositories.sqlite import SqliteTraceRepository
from app.services.orchestrator import ChatOrchestrator
from smart_ai_cli.agent_runner import AutonomousAgentRunner


class Google503ThenRetryAdapter(BaseProviderAdapter):
    """Simulates Google Gemini returning HTTP 503 with Retry-After, then recovering on retry."""

    def __init__(self, fail_times: int = 2):
        self.call_count = 0
        self.fail_times = fail_times

    @property
    def provider_name(self) -> str:
        return "google"

    async def generate(
        self,
        messages: List[ChatMessage],
        parameters: GenerationParameters,
        model_alias: str,
        timeout_seconds: float,
        tools: Optional[list] = None,
    ) -> NormalizedCompletion:
        self.call_count += 1
        if self.call_count <= self.fail_times:
            raise ProviderServerError(
                "Google Gemini returned 503 UNAVAILABLE due to high demand",
                status_code=503,
                retry_after_s=0.02,
            )
        return NormalizedCompletion(
            content="Recovered from Google 503 after retry!",
            finish_reason="stop",
            provider="google",
            model_alias=model_alias,
            input_tokens=12,
            output_tokens=8,
            total_tokens=20,
        )


class Google503ThenFallbackAdapter(BaseProviderAdapter):
    """Always raises 503 for primary model, succeeds on fallback model."""

    def __init__(self):
        self.attempts: List[str] = []

    @property
    def provider_name(self) -> str:
        return "google"

    async def generate(
        self,
        messages: List[ChatMessage],
        parameters: GenerationParameters,
        model_alias: str,
        timeout_seconds: float,
        tools: Optional[list] = None,
    ) -> NormalizedCompletion:
        self.attempts.append(model_alias)
        if model_alias == settings.CHEAP_MODEL_ALIAS:
            raise ProviderServerError("Google Gemini 503 UNAVAILABLE", status_code=503, retry_after_s=0.01)
        return NormalizedCompletion(
            content="Served via fallback provider!",
            finish_reason="stop",
            provider="openai",
            model_alias=model_alias,
            input_tokens=15,
            output_tokens=10,
            total_tokens=25,
        )


class AllProviders503Adapter(BaseProviderAdapter):
    """Every model/provider returns HTTP 503."""

    def __init__(self):
        self.attempts: List[str] = []

    @property
    def provider_name(self) -> str:
        return "google"

    async def generate(
        self,
        messages: List[ChatMessage],
        parameters: GenerationParameters,
        model_alias: str,
        timeout_seconds: float,
        tools: Optional[list] = None,
    ) -> NormalizedCompletion:
        self.attempts.append(model_alias)
        raise ProviderServerError("503 UNAVAILABLE", status_code=503, retry_after_s=0.01)


class NonRetryableAuthAdapter(BaseProviderAdapter):
    """Raises non-retryable ProviderAuthError / InvalidRequestError."""

    def __init__(self, exc: Exception):
        self.exc = exc
        self.call_count = 0

    @property
    def provider_name(self) -> str:
        return "google"

    async def generate(self, *args, **kwargs) -> NormalizedCompletion:
        self.call_count += 1
        raise self.exc


@pytest.mark.asyncio
async def test_google_503_followed_by_successful_retry(async_client: AsyncClient, test_repo: SqliteTraceRepository):
    default_circuit_registry.reset_all()
    adapter = Google503ThenRetryAdapter(fail_times=2)
    orch = ChatOrchestrator(repository=test_repo, default_adapter=adapter)
    app.dependency_overrides[get_orchestrator] = lambda: orch

    resp = await async_client.post("/v1/chat", json={"messages": [{"role": "user", "content": "Hello"}]})
    assert resp.status_code == 200
    data = resp.json()
    assert "Recovered from Google 503 after retry!" in data["choices"][0]["message"]["content"]
    assert adapter.call_count == 3
    assert data["routing"]["fallback_used"] is False


@pytest.mark.asyncio
async def test_provider_manager_google_503_retry_respects_retry_after():
    default_circuit_registry.reset_all()
    pm = ProviderManager()
    req = httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent")
    resp_503 = httpx.Response(
        503,
        headers={"Retry-After": "0.02"},
        json={"error": {"message": "The model is overloaded. Please try again later."}},
        request=req,
    )
    resp_200 = MagicMock()
    resp_200.status_code = 200
    resp_200.headers = {}
    resp_200.json.return_value = {
        "choices": [{"message": {"content": "Gemini recovered!"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }
    mock_client = MagicMock()
    mock_client.post = AsyncMock(side_effect=[resp_503, resp_200])

    with patch.object(pm, "_get_http_client", return_value=mock_client):
        result = await pm.execute(
            provider="google",
            api_key="AIzaFakeSecretKeyForTestOnly12345",
            model_id="gemini-2.5-flash",
            messages=[{"role": "user", "content": "Ping"}],
            max_attempts=3,
        )
    assert result.content == "Gemini recovered!"
    assert mock_client.post.await_count == 2


@pytest.mark.asyncio
async def test_google_503_followed_by_fallback_and_logging(
    async_client: AsyncClient, test_repo: SqliteTraceRepository, caplog
):
    default_circuit_registry.reset_all()
    caplog.set_level(logging.INFO)
    adapter = Google503ThenFallbackAdapter()
    orch = ChatOrchestrator(repository=test_repo, default_adapter=adapter)
    app.dependency_overrides[get_orchestrator] = lambda: orch

    resp = await async_client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "Fallback test"}], "routing": {"policy": "always_cheap"}},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["routing"]["fallback_used"] is True
    assert data["model"] == settings.FALLBACK_MODEL_ALIAS
    assert "Served via fallback provider!" in data["choices"][0]["message"]["content"]
    assert "final_fallback_provider=openai" in caplog.text
    assert "http_status=503" in caplog.text


@pytest.mark.asyncio
async def test_all_providers_unavailable_returns_clear_error_without_secrets(
    async_client: AsyncClient, test_repo: SqliteTraceRepository
):
    default_circuit_registry.reset_all()
    adapter = AllProviders503Adapter()
    orch = ChatOrchestrator(repository=test_repo, default_adapter=adapter)
    app.dependency_overrides[get_orchestrator] = lambda: orch

    resp = await async_client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "Secret prompt content"}], "routing": {"policy": "always_cheap"}},
    )
    assert resp.status_code == 503
    body_text = json.dumps(resp.json())
    assert "temporarily unavailable" in body_text.lower()
    assert "Secret prompt content" not in body_text
    assert "AIza" not in body_text


@pytest.mark.asyncio
async def test_non_retryable_errors_not_retried(async_client: AsyncClient, test_repo: SqliteTraceRepository):
    default_circuit_registry.reset_all()
    auth_adapter = NonRetryableAuthAdapter(ProviderAuthError("Invalid API key"))
    orch = ChatOrchestrator(repository=test_repo, default_adapter=auth_adapter)
    app.dependency_overrides[get_orchestrator] = lambda: orch

    resp = await async_client.post("/v1/chat", json={"messages": [{"role": "user", "content": "Test"}]})
    assert resp.status_code == 503
    # 0 retries on primary (1 call) + 0 retries on fallback (1 call) = 2 total calls, never retried
    assert auth_adapter.call_count == 2

    bad_req_adapter = NonRetryableAuthAdapter(InvalidRequestError("Malformed request payload"))
    orch2 = ChatOrchestrator(repository=test_repo, default_adapter=bad_req_adapter)
    app.dependency_overrides[get_orchestrator] = lambda: orch2
    resp2 = await async_client.post("/v1/chat", json={"messages": [{"role": "user", "content": "Test"}]})
    assert resp2.status_code == 400
    # 0 retries on primary + 0 retries on fallback
    assert bad_req_adapter.call_count <= 2


def test_circuit_breaker_recovers_after_temporary_unavailability():
    cb = CircuitBreaker("google:gemini-2.5-flash", config=CircuitBreakerConfig(failure_threshold=2, cooldown_seconds=0.05))
    cb.record_failure()
    cb.record_failure()
    assert cb.is_available() is False  # Temporarily OPEN, not permanently disabled

    import time

    time.sleep(0.06)
    assert cb.is_available() is True  # Transitions to HALF_OPEN probe
    cb.record_success()
    assert cb.is_available() is True
    assert cb.state.value == "CLOSED"


def test_no_fallback_duplication_of_file_writing_actions(tmp_path: Path):
    runner = AutonomousAgentRunner(client=MagicMock())
    written_paths = {}
    action = {
        "id": "call_1",
        "name": "write_file",
        "args": {"path": "hello.py", "content": "print('hi')\n"},
        "native": True,
    }
    ok1, out1 = runner._execute_action_with_guards(action, tmp_path, written_paths)
    assert ok1 is True
    assert (tmp_path / "hello.py").read_text(encoding="utf-8") == "print('hi')\n"

    # Simulate a fallback/retry attempt emitting the same write_file action
    ok2, out2 = runner._execute_action_with_guards(action, tmp_path, written_paths)
    assert ok2 is False
    assert "duplicate write_file" in out2.lower()
