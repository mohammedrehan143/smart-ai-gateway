"""Unified Multi-Provider API Abstraction for Real LLM Execution with Connection Pooling, Retries, and Circuit Breakers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, List, Optional
import httpx

from app.core.config import settings
from app.core.errors import (
    InvalidRequestError,
    ProviderAuthError,
    ProviderServerError,
    RateLimitError,
    RequestTimeoutError,
)
from app.core.logging import get_logger
from app.core.network_security import validate_provider_base_url
from app.core.prompts import GATEWAY_SYSTEM_PROMPT, sanitize_llm_response
from app.domain.circuit_breaker import default_circuit_registry
from app.domain.retry import calculate_backoff, is_retryable_error, parse_retry_after

logger = get_logger("agents.provider_manager")

GEMINI_API_VERSION = "v1beta"
GEMINI_NATIVE_BASE_URL = f"https://generativelanguage.googleapis.com/{GEMINI_API_VERSION}"
MODEL_DISCOVERY_CACHE_TTL_SECONDS = 300.0

PROVIDER_DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "groq": "https://api.groq.com/openai/v1",
    "google": f"{GEMINI_NATIVE_BASE_URL}/openai",
    "gemini": f"{GEMINI_NATIVE_BASE_URL}/openai",
    "anthropic": "https://api.anthropic.com/v1",
    "openai_compatible": "https://api.openai.com/v1",
}


def normalize_gemini_base_url(base_url: Optional[str], mode: str = "openai") -> str:
    """Normalizes Google Gemini base URL to supported v1beta API version (never v1main)."""
    raw = (base_url or "").strip().rstrip("/")
    if not raw or "generativelanguage.googleapis.com" in raw:
        # Replace unsupported v1main or bare domain with v1beta
        native_base = GEMINI_NATIVE_BASE_URL
        if raw and "generativelanguage.googleapis.com" in raw:
            prefix = raw.split("/v1", 1)[0].rstrip("/")
            native_base = f"{prefix}/{GEMINI_API_VERSION}"
        return f"{native_base}/openai" if mode == "openai" else native_base
    if mode == "native" and raw.endswith("/openai"):
        return raw[: -len("/openai")]
    return raw


def select_preferred_gemini_model(available_ids: List[str], agent_type: Optional[str] = None) -> str:
    """Selects preferred Gemini model strictly from models confirmed available by ListModels."""
    if not available_ids:
        raise InvalidRequestError(
            "No Gemini models supporting generateContent are available for this API key."
        )
    available_set = set(available_ids)
    if agent_type == "strong":
        preference_order = [
            "gemini-3.8-flash",
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "gemini-2.0-flash",
            "gemini-1.5-pro",
        ]
    else:
        # Use gemini-3.8-flash as preferred default only when confirmed in account's available list
        preference_order = [
            "gemini-3.8-flash",
            "gemini-2.5-flash",
            "gemini-2.0-flash",
            "gemini-1.5-flash",
            "gemini-2.5-pro",
        ]
    for candidate in preference_order:
        if candidate in available_set:
            return candidate
    return available_ids[0]

PROVIDER_DEFAULT_MODELS = {
    "openai": {"weak": "gpt-4o-mini", "strong": "gpt-4o"},
    "groq": {"weak": "llama-3.1-8b-instant", "strong": "llama-3.3-70b-versatile"},
    "google": {"weak": "gemini-3.8-flash", "strong": "gemini-3.8-flash"},
    "gemini": {"weak": "gemini-3.8-flash", "strong": "gemini-3.8-flash"},
    "anthropic": {"weak": "claude-3-haiku-20240307", "strong": "claude-3-5-sonnet-20241022"},
    "mock": {"weak": "mock-cheap", "strong": "mock-strong"},
}


def resolve_provider_model_id(provider: str, model_id: Optional[str], agent_type: Optional[str] = None) -> str:
    """Returns a valid model ID for the provider, filling sensible defaults if omitted."""
    p = (provider or "openai").lower().strip()
    cleaned = (model_id or "").strip()
    if p in ("google", "gemini") and cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    if not cleaned or (p in ("google", "gemini") and not cleaned.lower().startswith("gemini")):
        tier_key = "strong" if agent_type == "strong" else "weak"
        defaults = PROVIDER_DEFAULT_MODELS.get(p)
        if defaults:
            return defaults[tier_key]
        return "gpt-4o-mini"
    return cleaned


@dataclass
class ProviderResponse:
    content: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    model: str
    provider: str
    latency_ms: int
    finish_reason: str = "stop"
    raw_response: Dict[str, Any] = field(default_factory=dict)
    tool_calls: Optional[List[Dict[str, Any]]] = None
    reasoning_effort: Optional[str] = None


class ProviderManager:
    """Dispatches real API requests across OpenAI, Groq, Google Gemini, Anthropic, and OpenAI-compatible backends."""

    def __init__(self, default_timeout_s: float = 60.0):
        self.default_timeout_s = default_timeout_s
        self._client: Optional[httpx.AsyncClient] = None
        self._model_discovery_cache: Dict[tuple, Dict[str, Any]] = {}

    @staticmethod
    def _build_httpx_timeout(timeout_s: float) -> httpx.Timeout:
        """Builds granular httpx.Timeout with fast connect handshake and full generation read budget."""
        return httpx.Timeout(timeout_s, connect=min(10.0, timeout_s))

    def _get_http_client(self, timeout: Optional[float] = None) -> httpx.AsyncClient:
        """Returns or creates a pooled AsyncClient with connection reuse and keep-alive."""
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._build_httpx_timeout(timeout or self.default_timeout_s),
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=100, keepalive_expiry=60.0),
            )
        return self._client

    @staticmethod
    def _supports_reasoning_effort(provider: str, model_id: str) -> bool:
        """Returns True only for models known to accept the OpenAI reasoning_effort parameter."""
        m = model_id.lower().strip()
        p = provider.lower().strip()
        if m.startswith(("o1", "o3", "o4", "gpt-5")):
            return True
        if "gpt-oss" in m or "openai/" in m or "deepseek-r1" in m or "qwq" in m:
            return True
        if p in ("google", "gemini") and (m.startswith("gemini-2.5-") or m.startswith("gemini-3-")):
            return True
        return False

    @staticmethod
    def _extract_message_content(message: Dict[str, Any]) -> str:
        """Safely extracts text content from string or multimodal list-of-parts responses."""
        raw = message.get("content")
        if raw is None:
            return ""
        if isinstance(raw, list):
            parts = []
            for item in raw:
                if isinstance(item, dict):
                    if item.get("text"):
                        parts.append(str(item["text"]))
                elif isinstance(item, str):
                    parts.append(item)
            return "".join(parts)
        return str(raw)

    async def aclose(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def resolve_base_url(self, provider: str, custom_base_url: Optional[str] = None) -> str:
        """Determines appropriate API endpoint base URL with SSRF protection."""
        p = provider.lower().strip()
        if custom_base_url and custom_base_url.strip():
            validated = validate_provider_base_url(custom_base_url.strip())
            if validated:
                if p in ("google", "gemini"):
                    return normalize_gemini_base_url(validated, mode="openai")
                return validated
        if p in ("google", "gemini"):
            return normalize_gemini_base_url(None, mode="openai")
        return PROVIDER_DEFAULT_BASE_URLS.get(p, "https://api.openai.com/v1").rstrip("/")

    @staticmethod
    def _discovery_cache_key(provider: str, api_key: str, base_url: str) -> tuple:
        key_fp = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
        return (provider.lower().strip(), key_fp, base_url)

    def invalidate_model_cache(self, provider: str, api_key: str, base_url: Optional[str] = None) -> None:
        resolved = self.resolve_base_url(provider, base_url)
        self._model_discovery_cache.pop(self._discovery_cache_key(provider, api_key, resolved), None)

    async def discover_models(
        self,
        provider: str,
        api_key: str,
        base_url: Optional[str] = None,
        agent_type: Optional[str] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Discovers live available models for a provider key and caches results with TTL."""
        p = provider.lower().strip()
        resolved_openai_base = self.resolve_base_url(p, base_url)
        cache_key = self._discovery_cache_key(p, api_key, resolved_openai_base)

        if not force_refresh and cache_key in self._model_discovery_cache:
            entry = self._model_discovery_cache[cache_key]
            if time.time() - entry["cached_at"] < MODEL_DISCOVERY_CACHE_TTL_SECONDS:
                preferred = (
                    select_preferred_gemini_model(entry["model_ids"], agent_type)
                    if p in ("google", "gemini") and entry["model_ids"]
                    else (entry["model_ids"][0] if entry["model_ids"] else resolve_provider_model_id(p, None, agent_type))
                )
                return {**entry, "preferred_model": preferred, "cached": True}

        if p == "mock":
            ids = ["mock-cheap", "mock-strong"]
            return {
                "provider": p,
                "api_version": "mock",
                "models": [{"id": m, "display_name": m, "supported_methods": ["generateContent"]} for m in ids],
                "model_ids": ids,
                "preferred_model": resolve_provider_model_id(p, None, agent_type),
                "cached": False,
                "cached_at": time.time(),
            }

        client = self._get_http_client(15.0)
        req_timeout = self._build_httpx_timeout(15.0)

        if p in ("google", "gemini"):
            cleaned_headers = self._build_headers(p, api_key)
            native_base = normalize_gemini_base_url(base_url, mode="native")
            models_list: List[Dict[str, Any]] = []
            page_token: Optional[str] = None
            for _ in range(5):
                params = {"pageSize": "100"}
                if page_token:
                    params["pageToken"] = page_token
                try:
                    resp = await client.get(
                        f"{native_base}/models",
                        headers={"x-goog-api-key": cleaned_headers["x-goog-api-key"]},
                        params=params,
                        timeout=req_timeout,
                    )
                except httpx.TimeoutException as te:
                    raise RequestTimeoutError(f"ListModels request to {p} timed out") from te
                except httpx.RequestError as re_err:
                    raise ProviderServerError(f"Network error listing models for {p}: {re_err}") from re_err

                self._handle_error_response(resp, p)
                data = resp.json()
                for item in data.get("models", []):
                    methods = item.get("supportedGenerationMethods") or []
                    if "generateContent" not in methods:
                        continue
                    raw_name = str(item.get("name") or "")
                    clean_id = raw_name[len("models/") :] if raw_name.startswith("models/") else raw_name
                    if clean_id:
                        models_list.append(
                            {
                                "id": clean_id,
                                "display_name": item.get("displayName") or clean_id,
                                "supported_methods": methods,
                            }
                        )
                page_token = data.get("nextPageToken")
                if not page_token:
                    break

            model_ids = [m["id"] for m in models_list]
            if not model_ids:
                raise InvalidRequestError(
                    f"No Gemini models supporting generateContent are available for this API key (API version: {GEMINI_API_VERSION})."
                )
            preferred = select_preferred_gemini_model(model_ids, agent_type)
            result = {
                "provider": p,
                "api_version": GEMINI_API_VERSION,
                "models": models_list,
                "model_ids": model_ids,
                "preferred_model": preferred,
                "cached": False,
                "cached_at": time.time(),
            }
            self._model_discovery_cache[cache_key] = result
            return result

        # OpenAI / Groq / OpenAI-compatible /models discovery
        try:
            resp = await client.get(
                f"{resolved_openai_base}/models",
                headers=self._build_headers(p, api_key),
                timeout=req_timeout,
            )
            self._handle_error_response(resp, p)
            data = resp.json()
            models_list = [
                {"id": str(m.get("id")), "display_name": str(m.get("id")), "supported_methods": ["chat.completions"]}
                for m in data.get("data", [])
                if m.get("id")
            ]
        except Exception:
            fallback_id = resolve_provider_model_id(p, None, agent_type)
            models_list = [{"id": fallback_id, "display_name": fallback_id, "supported_methods": ["chat.completions"]}]

        model_ids = [m["id"] for m in models_list]
        result = {
            "provider": p,
            "api_version": "v1",
            "models": models_list,
            "model_ids": model_ids,
            "preferred_model": model_ids[0] if model_ids else resolve_provider_model_id(p, None, agent_type),
            "cached": False,
            "cached_at": time.time(),
        }
        self._model_discovery_cache[cache_key] = result
        return result

    def _build_headers(self, provider: str, api_key: str) -> Dict[str, str]:
        p = provider.lower().strip()
        cleaned_key = (api_key or "").strip().strip('"').strip("'")
        if cleaned_key.lower().startswith("bearer "):
            cleaned_key = cleaned_key[7:].strip()

        if p in ("google", "gemini"):
            if (
                not cleaned_key
                or cleaned_key == "PRESERVE_EXISTING"
                or "..." in cleaned_key
                or cleaned_key.startswith(("gsk_", "sk-ant-", "sk-proj-", "sk-"))
            ):
                raise ProviderAuthError(
                    "Invalid or missing Google Gemini API key. Please configure a valid Gemini API key (e.g. AIza...) in Agent Settings or GEMINI_API_KEY."
                )
            return {
                "Authorization": f"Bearer {cleaned_key}",
                "x-goog-api-key": cleaned_key,
                "Content-Type": "application/json",
            }
        if p == "anthropic":
            return {
                "x-api-key": cleaned_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        return {
            "Authorization": f"Bearer {cleaned_key}",
            "Content-Type": "application/json",
        }

    def _handle_error_response(self, response: httpx.Response, provider: str) -> None:
        """Translates HTTP error codes into categorized domain errors."""
        if response.is_success:
            return

        status = response.status_code
        err_text = response.text[:400]
        try:
            err_json = response.json()
            if "error" in err_json:
                err_detail = err_json["error"]
                if isinstance(err_detail, dict):
                    err_text = err_detail.get("message", err_text)
                else:
                    err_text = str(err_detail)
            elif "detail" in err_json:
                err_text = str(err_json["detail"])
        except Exception:
            pass

        if status in (401, 403) or (
            status == 400
            and any(tok in err_text.lower() for tok in ("valid api key", "api key not valid", "api_key_invalid"))
        ):
            raise ProviderAuthError(f"Authentication failed for {provider}: {err_text}")
        elif status == 408:
            raise RequestTimeoutError(f"Request to {provider} timed out (408): {err_text}")
        elif status == 429:
            retry_s = parse_retry_after(response.headers.get("Retry-After")) or 2.0
            raise RateLimitError(f"Rate limit exceeded for {provider}: {err_text}", retry_after_s=retry_s)
        elif status == 404:
            raise InvalidRequestError(f"Model or endpoint not found on {provider}: {err_text}")
        elif status >= 500:
            retry_s = parse_retry_after(response.headers.get("Retry-After"))
            raise ProviderServerError(
                f"{provider} returned server error ({status}): {err_text}",
                status_code=status,
                retry_after_s=retry_s,
            )
        else:
            raise InvalidRequestError(f"{provider} rejected request ({status}): {err_text}")

    async def test_connection(
        self,
        provider: str,
        api_key: str,
        model_id: Optional[str] = None,
        base_url: Optional[str] = None,
        agent_type: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Runs a minimal connectivity and credential verification probe."""
        start = time.time()
        p = provider.lower().strip()
        explicit_model = (model_id or "").strip()
        resolved_model = resolve_provider_model_id(provider, model_id, agent_type)
        if p == "mock":
            return {
                "success": True,
                "latency_ms": 1,
                "message": f"Successfully verified connection to mock ({resolved_model})",
                "sample_response": "Mock probe ok",
                "model_id": resolved_model,
            }

        # For Google/Gemini, prefer live ListModels discovery when no explicit model is specified
        if p in ("google", "gemini") and not explicit_model:
            try:
                discovered = await self.discover_models(p, api_key, base_url=base_url, agent_type=agent_type)
                resolved_model = discovered["preferred_model"]
            except Exception:
                pass

        test_messages = [{"role": "user", "content": "Ping"}]
        probe_timeout = timeout_seconds or 20.0
        try:
            res = await self.execute(
                provider=provider,
                api_key=api_key,
                model_id=resolved_model,
                messages=test_messages,
                temperature=0.0,
                max_tokens=5,
                base_url=base_url,
                timeout_seconds=probe_timeout,
                max_attempts=2,
                reasoning_effort="none",
            )
            elapsed_ms = int((time.time() - start) * 1000)
            actual_model = res.model or resolved_model
            return {
                "success": True,
                "latency_ms": elapsed_ms,
                "message": f"Successfully verified connection to {provider} ({actual_model})",
                "sample_response": res.content[:60],
                "model_id": actual_model,
            }
        except (InvalidRequestError, ProviderServerError, RateLimitError) as exc:
            # On 404 or transient 503/429 overload for Gemini, try another available ListModels candidate
            if p in ("google", "gemini"):
                try:
                    discovered = await self.discover_models(
                        p,
                        api_key,
                        base_url=base_url,
                        agent_type=agent_type,
                        force_refresh=isinstance(exc, InvalidRequestError),
                    )
                    alternates = [m for m in discovered["model_ids"] if m != resolved_model]
                    for alt_model in alternates[:2]:
                        try:
                            res = await self.execute(
                                provider=provider,
                                api_key=api_key,
                                model_id=alt_model,
                                messages=test_messages,
                                temperature=0.0,
                                max_tokens=5,
                                base_url=base_url,
                                timeout_seconds=probe_timeout,
                                max_attempts=1,
                                reasoning_effort="none",
                            )
                            elapsed_ms = int((time.time() - start) * 1000)
                            return {
                                "success": True,
                                "latency_ms": elapsed_ms,
                                "message": f"Successfully verified connection to {provider} ({alt_model})",
                                "sample_response": res.content[:60],
                                "model_id": alt_model,
                                "available_models": discovered["model_ids"],
                            }
                        except Exception:
                            continue
                except Exception as disc_exc:
                    elapsed_ms = int((time.time() - start) * 1000)
                    return {
                        "success": False,
                        "latency_ms": elapsed_ms,
                        "error": f"{exc} (Discovery note: {disc_exc})",
                    }
            elapsed_ms = int((time.time() - start) * 1000)
            return {
                "success": False,
                "latency_ms": elapsed_ms,
                "error": str(exc),
            }
        except Exception as exc:
            elapsed_ms = int((time.time() - start) * 1000)
            return {
                "success": False,
                "latency_ms": elapsed_ms,
                "error": str(exc),
            }

    async def execute(
        self,
        provider: str,
        api_key: str,
        model_id: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int = 1024,
        base_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_attempts: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ProviderResponse:
        """Executes a real prompt completion with exponential backoff and circuit breaker tracking."""
        p = provider.lower().strip()
        model_id = resolve_provider_model_id(p, model_id)
        eff_timeout = timeout_seconds or settings.get_provider_timeout(p)
        attempts_limit = max_attempts or getattr(settings, "MAX_PROVIDER_ATTEMPTS", 3)
        last_exception: Optional[Exception] = None
        req_start = time.time()

        for attempt in range(1, attempts_limit + 1):
            try:
                resp = await self._execute_single_attempt(
                    provider=p,
                    api_key=api_key,
                    model_id=model_id,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    base_url=base_url,
                    timeout_seconds=eff_timeout,
                    reasoning_effort=reasoning_effort,
                    tools=tools,
                )
                default_circuit_registry.record_outcome(model_id, success=True)
                logger.info(
                    f"[PROVIDER_DIAG] provider={p} model={model_id} start_ts={req_start:.3f} "
                    f"duration_ms={int((time.time() - req_start) * 1000)} timeout_s={eff_timeout} "
                    f"attempts={attempt} http_status=200 failure_category=none"
                )
                return resp
            except Exception as exc:
                last_exception = exc
                # Auto-recover from retired/unavailable Gemini model (404 / NOT_FOUND) via ListModels
                if (
                    p in ("google", "gemini")
                    and isinstance(exc, InvalidRequestError)
                    and any(
                        tok in str(exc).lower()
                        for tok in ("not found", "no longer available", "not supported for generatecontent")
                    )
                ):
                    try:
                        discovered = await self.discover_models(p, api_key, base_url=base_url, force_refresh=True)
                        recovered_model = select_preferred_gemini_model(discovered["model_ids"])
                        if recovered_model != model_id:
                            resp = await self._execute_single_attempt(
                                provider=p,
                                api_key=api_key,
                                model_id=recovered_model,
                                messages=messages,
                                temperature=temperature,
                                max_tokens=max_tokens,
                                base_url=base_url,
                                timeout_seconds=eff_timeout,
                                reasoning_effort=reasoning_effort,
                                tools=tools,
                            )
                            default_circuit_registry.record_outcome(recovered_model, success=True)
                            return resp
                    except Exception:
                        pass

                is_retryable = is_retryable_error(exc) or isinstance(exc, (httpx.TimeoutException, httpx.RequestError))
                if not is_retryable or attempt >= attempts_limit:
                    # If Google 503/429 exhausted retries on this model, try an alternate available Gemini model
                    if p in ("google", "gemini") and isinstance(exc, (ProviderServerError, RateLimitError)):
                        try:
                            discovered = await self.discover_models(p, api_key, base_url=base_url)
                            for alt_model in discovered["model_ids"]:
                                if alt_model != model_id and default_circuit_registry.is_model_healthy(alt_model):
                                    resp = await self._execute_single_attempt(
                                        provider=p,
                                        api_key=api_key,
                                        model_id=alt_model,
                                        messages=messages,
                                        temperature=temperature,
                                        max_tokens=max_tokens,
                                        base_url=base_url,
                                        timeout_seconds=eff_timeout,
                                        reasoning_effort=reasoning_effort,
                                        tools=tools,
                                    )
                                    default_circuit_registry.record_outcome(alt_model, success=True)
                                    logger.info(
                                        f"[PROVIDER_DIAG] provider={p} model={model_id} http_status={getattr(exc, 'status_code', 503)} "
                                        f"retry_attempts={attempt} final_fallback_provider={p}:{alt_model}"
                                    )
                                    return resp
                        except Exception:
                            pass

                    if getattr(exc, "status_code", None) == 404 or isinstance(exc, InvalidRequestError):
                        self.invalidate_model_cache(p, api_key, base_url)
                    default_circuit_registry.record_outcome(model_id, success=False, error=exc)
                    logger.warning(
                        f"[PROVIDER_DIAG] provider={p} model={model_id} start_ts={req_start:.3f} "
                        f"duration_ms={int((time.time() - req_start) * 1000)} timeout_s={eff_timeout} "
                        f"retry_attempts={attempt} http_status={getattr(exc, 'status_code', 'err')} "
                        f"failure_category={getattr(exc, 'error_type', type(exc).__name__)} "
                        f"final_fallback_provider=none"
                    )
                    raise exc

                retry_after_s = getattr(exc, "retry_after_s", None)
                backoff_delay = calculate_backoff(
                    attempt,
                    base_delay_s=0.5,
                    max_delay_s=8.0,
                    jitter=True,
                    retry_after_s=retry_s if (retry_s := retry_after_s) else None,
                )
                logger.warning(
                    f"[PROVIDER_RETRY] provider={p} model={model_id} http_status={getattr(exc, 'status_code', 'err')} "
                    f"retry_attempts={attempt} delay_s={backoff_delay:.2f}"
                )
                await asyncio.sleep(backoff_delay)

        if last_exception:
            raise last_exception
        raise ProviderServerError(f"Failed to execute request on {p}:{model_id} after {attempts_limit} attempts")

    async def _execute_single_attempt(
        self,
        provider: str,
        api_key: str,
        model_id: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int = 1024,
        base_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        reasoning_effort: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> ProviderResponse:
        start_time = time.time()
        timeout = timeout_seconds or self.default_timeout_s
        resolved_base = self.resolve_base_url(provider, base_url)

        has_system = any(m.get("role") == "system" for m in messages)
        formatted_messages = list(messages)
        if not has_system:
            formatted_messages = [{"role": "system", "content": GATEWAY_SYSTEM_PROMPT}] + formatted_messages

        if provider == "mock":
            last_user_msg = ""
            for m in reversed(messages):
                if m.get("role") == "user":
                    last_user_msg = m.get("content", "")
                    break
            elapsed_ms = int((time.time() - start_time) * 1000)
            p_tokens = max(1, len(last_user_msg.split()) * 2)
            c_tokens = 40
            return ProviderResponse(
                content=f"[Mock Response ({model_id})] Deterministic mock completion for: {last_user_msg[:60]}",
                prompt_tokens=p_tokens,
                completion_tokens=c_tokens,
                total_tokens=p_tokens + c_tokens,
                model=model_id,
                provider="mock",
                latency_ms=max(1, elapsed_ms),
                finish_reason="stop",
                raw_response={"mock": True, "model": model_id},
                reasoning_effort=reasoning_effort,
            )

        if provider == "anthropic" and "api.anthropic.com" in resolved_base:
            return await self._execute_anthropic_native(
                api_key=api_key,
                model_id=model_id,
                messages=formatted_messages,
                temperature=temperature,
                max_tokens=max_tokens,
                base_url=resolved_base,
                timeout=timeout,
                start_time=start_time,
            )

        url = f"{resolved_base}/chat/completions"
        headers = self._build_headers(provider, api_key)

        is_modern_or_reasoning = (
            "openai/" in model_id.lower()
            or "gpt-oss" in model_id.lower()
            or model_id.lower().startswith("o1")
            or model_id.lower().startswith("o3")
            or "deepseek-r1" in model_id.lower()
        )

        payload: Dict[str, Any] = {
            "model": model_id,
            "messages": formatted_messages,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools

        eff = (
            reasoning_effort
            if (reasoning_effort and reasoning_effort != "none" and self._supports_reasoning_effort(provider, model_id))
            else ("high" if is_modern_or_reasoning and max_tokens > 16 else None)
        )

        if is_modern_or_reasoning:
            payload["max_completion_tokens"] = max_tokens
            if eff:
                payload["reasoning_effort"] = eff
            if temperature is not None:
                payload["temperature"] = temperature
        else:
            payload["max_tokens"] = max_tokens
            if eff:
                payload["reasoning_effort"] = eff
            if temperature is not None:
                payload["temperature"] = temperature

        client = self._get_http_client(timeout)
        req_timeout = self._build_httpx_timeout(timeout)
        try:
            response = await client.post(url, json=payload, headers=headers, timeout=req_timeout)
            if response.status_code == 400:
                err_lower = response.text.lower()
                retried_400 = False
                if "reasoning_effort" in err_lower and "reasoning_effort" in payload:
                    payload.pop("reasoning_effort", None)
                    eff = None
                    retried_400 = True
                if "max_completion_tokens" in err_lower or "max_tokens" in err_lower:
                    if "max_tokens" in payload:
                        payload.pop("max_tokens", None)
                        payload["max_completion_tokens"] = max_tokens
                        retried_400 = True
                    elif "max_completion_tokens" in payload:
                        payload.pop("max_completion_tokens", None)
                        payload["max_tokens"] = max_tokens
                        retried_400 = True
                if retried_400:
                    response = await client.post(url, json=payload, headers=headers, timeout=req_timeout)
        except httpx.TimeoutException as te:
            raise RequestTimeoutError(f"Request to {provider} timed out after {timeout}s") from te
        except httpx.RequestError as re:
            raise ProviderServerError(f"Network transport failure contacting {provider}: {re}") from re

        self._handle_error_response(response, provider)
        data = response.json()

        choices = data.get("choices", [])
        if not choices:
            raise ProviderServerError(f"Malformed response from {provider}: no choices array returned")

        first_msg = choices[0].get("message", {})
        raw_content = self._extract_message_content(first_msg)
        content = sanitize_llm_response(raw_content)
        finish_reason = choices[0].get("finish_reason", "stop")
        tool_calls = first_msg.get("tool_calls")
        usage = data.get("usage", {})
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
        total_tokens = usage.get("total_tokens", prompt_tokens + completion_tokens)
        latency_ms = int((time.time() - start_time) * 1000)

        return ProviderResponse(
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            model=model_id,
            provider=provider,
            latency_ms=latency_ms,
            finish_reason=finish_reason,
            raw_response=data,
            tool_calls=tool_calls,
            reasoning_effort=eff,
        )

    async def _execute_anthropic_native(
        self,
        api_key: str,
        model_id: str,
        messages: List[Dict[str, str]],
        temperature: float,
        max_tokens: int,
        base_url: str,
        timeout: float,
        start_time: float,
    ) -> ProviderResponse:
        url = f"{base_url}/messages"
        headers = self._build_headers("anthropic", api_key)

        system_text = ""
        user_assistant_messages = []
        for m in messages:
            if m.get("role") == "system":
                system_text = m.get("content", "")
            else:
                user_assistant_messages.append({"role": m.get("role"), "content": m.get("content")})

        payload: Dict[str, Any] = {
            "model": model_id,
            "messages": user_assistant_messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if system_text:
            payload["system"] = system_text

        client = self._get_http_client(timeout)
        try:
            response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as te:
            raise RequestTimeoutError(f"Anthropic request timed out after {timeout}s") from te
        except httpx.RequestError as re:
            raise ProviderServerError(f"Network error contacting Anthropic: {re}") from re

        self._handle_error_response(response, "anthropic")
        data = response.json()

        content_blocks = data.get("content", [])
        text = "".join(b.get("text", "") for b in content_blocks if b.get("type") == "text")
        usage = data.get("usage", {})
        prompt_tokens = usage.get("input_tokens", 0)
        completion_tokens = usage.get("output_tokens", 0)
        latency_ms = int((time.time() - start_time) * 1000)

        return ProviderResponse(
            content=text,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            model=model_id,
            provider="anthropic",
            latency_ms=latency_ms,
            finish_reason=data.get("stop_reason", "end_turn"),
            raw_response=data,
        )

    async def stream_execute(
        self,
        provider: str,
        api_key: str,
        model_id: str,
        messages: List[Dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int = 1024,
        base_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        p = provider.lower().strip()
        model_id = resolve_provider_model_id(p, model_id)
        if p == "mock":
            tokens = ["Mock ", "streaming ", "completion ", "for ", "model ", model_id]
            for tok in tokens:
                await asyncio.sleep(0.01)
                yield {
                    "choices": [{"delta": {"content": tok}, "index": 0, "finish_reason": None}],
                    "model": model_id,
                }
            return

        timeout = timeout_seconds or settings.get_provider_timeout(p)
        req_timeout = self._build_httpx_timeout(timeout)
        req_start = time.time()
        ttft_ms: Optional[int] = None
        received_any_token = False
        resolved_base = self.resolve_base_url(p, base_url)
        url = f"{resolved_base}/chat/completions"
        headers = self._build_headers(p, api_key)

        is_modern_or_reasoning = (
            "openai/" in model_id.lower()
            or "gpt-oss" in model_id.lower()
            or model_id.lower().startswith("o1")
            or model_id.lower().startswith("o3")
            or "deepseek-r1" in model_id.lower()
        )

        has_system = any(m.get("role") == "system" for m in messages)
        formatted_messages = list(messages)
        if not has_system:
            formatted_messages = [{"role": "system", "content": GATEWAY_SYSTEM_PROMPT}] + formatted_messages

        payload: Dict[str, Any] = {
            "model": model_id,
            "messages": formatted_messages,
            "stream": True,
        }

        if is_modern_or_reasoning:
            payload["max_completion_tokens"] = max_tokens
            if self._supports_reasoning_effort(p, model_id):
                payload["reasoning_effort"] = "medium"
            if temperature is not None:
                payload["temperature"] = temperature
        else:
            payload["max_tokens"] = max_tokens
            if temperature is not None:
                payload["temperature"] = temperature

        client = self._get_http_client(timeout)
        for attempt in range(2):
            try:
                async with client.stream("POST", url, json=payload, headers=headers, timeout=req_timeout) as resp:
                    if not resp.is_success:
                        await resp.aread()
                        if attempt == 0 and resp.status_code == 400:
                            err_lower = resp.text.lower()
                            retried_400 = False
                            if "reasoning_effort" in err_lower and "reasoning_effort" in payload:
                                payload.pop("reasoning_effort", None)
                                retried_400 = True
                            if "max_completion_tokens" in err_lower or "max_tokens" in err_lower:
                                if "max_tokens" in payload:
                                    payload.pop("max_tokens", None)
                                    payload["max_completion_tokens"] = max_tokens
                                    retried_400 = True
                                elif "max_completion_tokens" in payload:
                                    payload.pop("max_completion_tokens", None)
                                    payload["max_tokens"] = max_tokens
                                    retried_400 = True
                            if retried_400:
                                continue
                        self._handle_error_response(resp, p)
                    async for line in resp.aiter_lines():
                        if not line or not line.strip():
                            continue
                        line_str = line.strip()
                        if line_str.startswith("data: "):
                            raw_data = line_str[6:].strip()
                            if raw_data == "[DONE]":
                                break
                            try:
                                chunk = json.loads(raw_data)
                                choices = chunk.get("choices", [])
                                if choices:
                                    delta = choices[0].get("delta", {})
                                    if not delta.get("content") and (
                                        delta.get("reasoning") or delta.get("reasoning_content")
                                    ):
                                        continue
                                    if delta.get("content") and ttft_ms is None:
                                        ttft_ms = int((time.time() - req_start) * 1000)
                                        received_any_token = True
                                yield chunk
                            except json.JSONDecodeError:
                                continue
                    logger.info(
                        f"[STREAM_DIAG] provider={p} model={model_id} start_ts={req_start:.3f} "
                        f"ttft_ms={ttft_ms} duration_ms={int((time.time() - req_start) * 1000)} "
                        f"timeout_s={timeout} attempts={attempt + 1} http_status=200 failure_category=none"
                    )
                    break
            except httpx.TimeoutException as te:
                logger.warning(
                    f"[STREAM_DIAG] provider={p} model={model_id} start_ts={req_start:.3f} "
                    f"ttft_ms={ttft_ms} duration_ms={int((time.time() - req_start) * 1000)} "
                    f"timeout_s={timeout} attempts={attempt + 1} http_status=408 failure_category=timeout"
                )
                if received_any_token:
                    yield {
                        "choices": [{"delta": {"content": "\n\n[Stream interrupted due to timeout; partial output preserved]"}, "index": 0, "finish_reason": "length"}],
                        "model": model_id,
                    }
                    return
                raise RequestTimeoutError(f"Request to {p} timed out after {timeout}s") from te
            except httpx.RequestError as re_err:
                logger.warning(
                    f"[STREAM_DIAG] provider={p} model={model_id} start_ts={req_start:.3f} "
                    f"ttft_ms={ttft_ms} duration_ms={int((time.time() - req_start) * 1000)} "
                    f"timeout_s={timeout} attempts={attempt + 1} http_status=503 failure_category=network_error"
                )
                if received_any_token:
                    yield {
                        "choices": [{"delta": {"content": "\n\n[Stream interrupted due to network error; partial output preserved]"}, "index": 0, "finish_reason": "length"}],
                        "model": model_id,
                    }
                    return
                raise ProviderServerError(f"Network transport failure contacting {p}: {re_err}") from re_err


# Global singleton instance
default_provider_manager = ProviderManager()
