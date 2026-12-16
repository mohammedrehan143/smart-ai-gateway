"""Dynamic provider adapter resolving between real hosted credentials, BYOK keys, and mock adapters."""

from __future__ import annotations

import os
import time
from typing import List, Optional
from app.core.config import settings
from app.core.errors import ProviderAuthError
from app.domain.byok import default_byok_manager
from app.domain.circuit_breaker import default_circuit_registry
from app.domain.entities import ChatMessage, GenerationParameters, NormalizedCompletion
from app.domain.registry import registry
from app.providers.base import BaseProviderAdapter
from app.providers.mock import MockProviderAdapter
from app.providers.openai_compatible import OpenAICompatibleAdapter


def is_mock_mode_explicitly_enabled() -> bool:
    """Determines whether mock execution mode is explicitly enabled (test suite only)."""
    import os
    import sys

    if os.environ.get("APP_ENV") == "test" or "pytest" in sys.modules:
        return True
    return False


def _is_real_key(key: Optional[str]) -> bool:
    """Checks if a credential string is a real upstream API key rather than dummy test data."""
    if not key:
        return False
    cleaned = key.strip().strip('"').strip("'")
    if len(cleaned) < 8 or "..." in cleaned or cleaned == "********":
        return False
    k = cleaned.lower()
    if any(dummy in k for dummy in ("sample", "mock", "dummy", "fake", "placeholder", "test", "preserve_existing")):
        return False
    return True


class RealAgentAdapter(BaseProviderAdapter):
    """Executes real AI models via the unified ProviderManager using configured BYOK credentials."""

    def __init__(self, provider: str, api_key: str, model_id: str, base_url: Optional[str] = None):
        self._provider = provider
        self._api_key = api_key
        self._model_id = model_id
        self._base_url = base_url

    @property
    def provider_name(self) -> str:
        return self._provider

    async def generate(
        self,
        messages: List[ChatMessage],
        parameters: GenerationParameters,
        model_alias: str,
        timeout_seconds: float,
        tools: Optional[list] = None,
    ) -> NormalizedCompletion:
        from agents.provider_manager import default_provider_manager

        formatted_messages = [{"role": m.role, "content": m.content} for m in messages]
        resp = await default_provider_manager.execute(
            provider=self._provider,
            api_key=self._api_key,
            model_id=self._model_id,
            messages=formatted_messages,
            temperature=parameters.temperature,
            max_tokens=parameters.max_output_tokens or 1024,
            base_url=self._base_url,
            timeout_seconds=timeout_seconds,
        )

        return NormalizedCompletion(
            content=resp.content,
            finish_reason="stop",
            provider=self._provider,
            model_alias=self._model_id,
            provider_request_id=f"real_{int(time.time() * 1000)}",
            input_tokens=resp.prompt_tokens,
            output_tokens=resp.completion_tokens,
            total_tokens=resp.total_tokens,
            raw_usage_available=True,
            is_mock=False,
        )


class DynamicProviderAdapter(BaseProviderAdapter):
    """Dynamically routes upstream requests to appropriate BYOK credentials, system keys, or mock adapter."""

    def __init__(self):
        self._mock_adapter = MockProviderAdapter()

    @property
    def provider_name(self) -> str:
        return "dynamic_gateway"

    def _resolve_adapter(self, model_alias: str, user_id: Optional[str] = None) -> BaseProviderAdapter:
        effective_user_id = user_id or "default_user"
        meta = registry.get_model(model_alias)
        tier = meta.tier if meta else ("cheap" if ("cheap" in model_alias.lower() or "flash" in model_alias.lower()) else "strong")
        provider_name = meta.provider if meta else ("google" if "gemini" in model_alias.lower() else "openai")
        cfg = None

        # 1. User BYOK Credentials Priority: Check Dual-Agent Configuration from CredentialManager
        try:
            from agents.credential_manager import default_credential_manager

            target_agent = "weak" if tier == "cheap" else "strong"
            cfg = default_credential_manager.get_agent_config(effective_user_id, target_agent)

            # Strong Agent must strictly use its own configuration; never borrow Weak Agent credentials
            if cfg and cfg.is_enabled and cfg.encrypted_key:
                raw_key = cfg.get_plaintext_key()
                if _is_real_key(raw_key):
                    return RealAgentAdapter(
                        provider=cfg.provider,
                        api_key=raw_key,
                        model_id=cfg.model_id,
                        base_url=cfg.base_url,
                    )
        except Exception:
            pass

        # 2. User BYOK Credentials Priority: Check BYOK Manager for direct user provider key
        if user_id:
            byok_providers = [provider_name]
            if provider_name == "google":
                byok_providers.append("gemini")
            elif provider_name == "gemini":
                byok_providers.append("google")
            for bp in byok_providers:
                user_key = default_byok_manager.get_plaintext_key(user_id, bp)
                if user_key and _is_real_key(user_key):
                    from agents.provider_manager import PROVIDER_DEFAULT_BASE_URLS

                    default_url = PROVIDER_DEFAULT_BASE_URLS.get(bp.lower(), settings.PROVIDER_BASE_URL)
                    user_base_url = default_byok_manager.get_base_url(user_id, bp) or default_url
                    return RealAgentAdapter(
                        provider=bp,
                        api_key=user_key,
                        model_id=model_alias,
                        base_url=user_base_url,
                    )

        # 3. Environment variables (Only in development/local mode, or system admin)
        # In production mode, tenant requests must NEVER silently fall back to shared server credentials!
        if settings.APP_ENV == "production" and user_id and user_id not in ("admin", "default_user"):
            raise ProviderAuthError(
                f"No BYOK credential configured for tenant '{user_id}' on provider '{provider_name}'. "
                f"Please register your API key at POST /v1/credentials before sending inference requests."
            )

        gemini_env_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        is_gemini_target = provider_name in ("google", "gemini") or "gemini" in model_alias.lower()

        if tier == "cheap":
            if is_gemini_target and _is_real_key(gemini_env_key):
                return RealAgentAdapter(
                    provider="google",
                    api_key=gemini_env_key,
                    model_id=model_alias if "gemini" in model_alias.lower() else "gemini-2.5-flash",
                    base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                )
            groq_env_key = os.environ.get("GROQ_API_KEY")
            if _is_real_key(groq_env_key):
                return RealAgentAdapter(
                    provider="groq",
                    api_key=groq_env_key,
                    model_id="openai/gpt-oss-120b",
                    base_url="https://api.groq.com/openai/v1",
                )
            openai_env_key = os.environ.get("OPENAI_API_KEY")
            if _is_real_key(openai_env_key):
                return RealAgentAdapter(
                    provider="openai",
                    api_key=openai_env_key,
                    model_id="gpt-4o-mini",
                )
            if _is_real_key(gemini_env_key):
                return RealAgentAdapter(
                    provider="google",
                    api_key=gemini_env_key,
                    model_id="gemini-3.8-flash",
                    base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                )
            cheap_key = settings.CHEAP_PROVIDER_API_KEY or settings.PROVIDER_API_KEY
            if cheap_key and _is_real_key(cheap_key):
                return OpenAICompatibleAdapter(
                    api_key=cheap_key,
                    base_url=settings.CHEAP_PROVIDER_BASE_URL or settings.PROVIDER_BASE_URL,
                )
        else:
            # Strong tier strictly uses configured strong provider credentials (never Weak Agent's GROQ_API_KEY).
            if is_gemini_target and _is_real_key(gemini_env_key):
                return RealAgentAdapter(
                    provider="google",
                    api_key=gemini_env_key,
                    model_id=model_alias if "gemini" in model_alias.lower() else "gemini-3.8-flash",
                    base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                )
            openai_env_key = os.environ.get("OPENAI_API_KEY")
            if _is_real_key(openai_env_key):
                return RealAgentAdapter(
                    provider="openai",
                    api_key=openai_env_key,
                    model_id=model_alias if provider_name == "openai" else "gpt-4o",
                )
            if _is_real_key(gemini_env_key):
                return RealAgentAdapter(
                    provider="google",
                    api_key=gemini_env_key,
                    model_id=model_alias if "gemini" in model_alias.lower() else "gemini-3.8-flash",
                    base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                )
            strong_key = settings.STRONG_PROVIDER_API_KEY or settings.PROVIDER_API_KEY
            if strong_key and _is_real_key(strong_key):
                return OpenAICompatibleAdapter(
                    api_key=strong_key,
                    base_url=settings.STRONG_PROVIDER_BASE_URL or settings.PROVIDER_BASE_URL,
                )

        # 4. Explicit Mock Models (only if explicitly named mock)
        if "mock" in model_alias.lower():
            return self._mock_adapter

        # In Strong tier, NEVER silently fall back to mock adapter!
        if tier == "strong":
            raise ProviderAuthError(
                "Strong Agent API key is not configured. Please configure your Strong Agent provider and API key in Agent Settings (or run 'smartai login' / set OPENAI_API_KEY)."
            )

        # 5. Cheap tier in test suite, local dev, or when mock is configured
        if (
            is_mock_mode_explicitly_enabled()
            or getattr(settings, "ENABLE_MOCK_GATEWAY", False)
            or getattr(settings, "APP_ENV", "") != "production"
            or (cfg and cfg.is_enabled and (cfg.provider == "mock" or "mock" in (cfg.model_id or "").lower()))
        ):
            return self._mock_adapter

        raise ProviderAuthError(
            f"No live API key configured for weak agent ({model_alias}). "
            f"Please configure your API key in Agent Settings or set GROQ_API_KEY in your environment."
        )

    async def generate(
        self,
        messages: List[ChatMessage],
        parameters: GenerationParameters,
        model_alias: str,
        timeout_seconds: float,
        tools: Optional[list] = None,
        user_id: Optional[str] = None,
    ) -> NormalizedCompletion:
        adapter = self._resolve_adapter(model_alias, user_id=user_id)
        try:
            res = await adapter.generate(
                messages=messages,
                parameters=parameters,
                model_alias=model_alias,
                timeout_seconds=timeout_seconds,
                tools=tools,
            )
            default_circuit_registry.record_outcome(model_alias, success=True)
            return res
        except Exception as exc:
            default_circuit_registry.record_outcome(model_alias, success=False, error=exc)
            raise exc
