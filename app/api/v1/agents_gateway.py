"""FastAPI Endpoints for Multi-Agent Configuration, Real Gateway Execution, and Analytics."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agents import (
    default_credential_manager,
    default_execution_engine,
    default_provider_manager,
)
from agents.provider_manager import resolve_provider_model_id
from app.api.deps import AuthenticatedUser, get_authenticated_user, verify_gateway_auth
from app.domain.multilingual import build_multilingual_instruction

router = APIRouter(tags=["Agents & Gateway"])


# ---------------------------------------------------------------------------
# Pydantic Request / Response Schemas
# ---------------------------------------------------------------------------


class AgentConfigureRequest(BaseModel):
    agent_type: Literal["weak", "strong"] = Field(..., description="Agent tier to configure: weak or strong")
    provider: str = Field(..., description="Provider name: openai, groq, google, anthropic, openai_compatible")
    api_key: str = Field(..., min_length=3, description="Provider API key to securely encrypt and store")
    model_id: Optional[str] = Field(None, description="Model ID (auto-filled from provider defaults if omitted)")
    base_url: Optional[str] = Field(None, description="Custom endpoint base URL if applicable")
    temperature: float = Field(0.2, ge=0.0, le=2.0, description="Sampling temperature")
    max_tokens: int = Field(1024, ge=1, le=128000, description="Maximum completion tokens")
    is_enabled: bool = Field(True, description="Whether agent is active")


class AgentTestRequest(BaseModel):
    provider: str = Field(..., description="Provider name")
    api_key: Optional[str] = Field(None, description="API key to test (if omitted, uses saved key)")
    model_id: Optional[str] = Field(None, description="Model ID to test (auto-filled from provider defaults if omitted)")
    base_url: Optional[str] = Field(None, description="Custom endpoint base URL")
    agent_type: Optional[Literal["weak", "strong"]] = Field(None, description="Optional agent type to test saved key")


class AgentModelDiscoverRequest(BaseModel):
    provider: str = Field(..., description="Provider name: google, openai, groq, anthropic")
    api_key: Optional[str] = Field(None, description="Optional API key (if omitted, uses saved key)")
    base_url: Optional[str] = Field(None, description="Optional custom base URL")
    agent_type: Optional[Literal["weak", "strong"]] = Field(None, description="Optional agent tier for default selection")
    force_refresh: bool = Field(False, description="Bypass model discovery cache")


class GatewayExecuteRequest(BaseModel):
    prompt: str = Field(..., min_length=1, description="User prompt to classify, route, and execute")
    mode: Optional[str] = Field(
        "auto", description="Routing mode: auto, fast, balanced, strong, expert (or legacy adaptive, weak)"
    )
    temperature: Optional[float] = Field(None, ge=0.0, le=2.0)
    max_tokens: Optional[int] = Field(None, ge=1)
    conversation_history: Optional[List[Dict[str, str]]] = Field(None, description="Multi-turn conversation context")
    tools: Optional[List[Dict[str, Any]]] = Field(None, description="Optional tools for agent orchestration")
    language: Optional[str] = Field(None, description="Preferred response language: en, hi, kn")


def _inject_language_context(
    history: Optional[List[Dict[str, str]]],
    language: Optional[str],
    prompt: str,
) -> Optional[List[Dict[str, str]]]:
    instruction = build_multilingual_instruction(language, prompt)
    if not instruction:
        return history
    return [{"role": "system", "content": instruction}] + list(history or [])


class SessionModeRequest(BaseModel):
    mode: str = Field(..., description="Mode to set: auto, fast, balanced, strong, expert")
    user_id: Optional[str] = Field(None, description="Optional target user ID")


def _resolve_effective_user(user: AuthenticatedUser, x_user_id: Optional[str]) -> str:
    """Enforces that only admin callers can act on behalf of another user_id."""
    if user.is_admin and x_user_id:
        return x_user_id
    return user.user_id


# ---------------------------------------------------------------------------
# 1. Agent Configuration Endpoints (/api/agents)
# ---------------------------------------------------------------------------


@router.post(
    "/api/agents/configure",
    status_code=status.HTTP_200_OK,
    summary="Configure Weak or Strong Agent with provider, encrypted API key, and model parameters",
)
async def configure_agent(
    payload: AgentConfigureRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    effective_user = _resolve_effective_user(user, x_user_id)
    resolved_model_id = resolve_provider_model_id(payload.provider, payload.model_id, payload.agent_type)
    config = default_credential_manager.store_agent_config(
        user_id=effective_user,
        agent_type=payload.agent_type,
        provider=payload.provider,
        api_key=payload.api_key,
        model_id=resolved_model_id,
        base_url=payload.base_url,
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
        is_enabled=payload.is_enabled,
    )
    return {
        "status": "configured",
        "agent": config.to_safe_dict(),
    }


@router.get(
    "/api/agents/config",
    status_code=status.HTTP_200_OK,
    summary="Get current configurations for Weak and Strong Agents (with masked credentials)",
)
async def get_agent_configurations(
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    effective_user = _resolve_effective_user(user, x_user_id)
    configs = default_credential_manager.list_agent_configs(effective_user)
    return {
        "user_id": effective_user,
        "agents": configs,
    }


@router.post(
    "/api/agents/test",
    status_code=status.HTTP_200_OK,
    summary="Test connectivity with a model provider using real API request probe",
)
async def test_agent_connection(
    payload: AgentTestRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    effective_user = _resolve_effective_user(user, x_user_id)
    api_key = payload.api_key

    # If api_key not provided or masked, fetch from saved config
    if not api_key or "..." in api_key or api_key == "********":
        if payload.agent_type:
            saved = default_credential_manager.get_agent_config(effective_user, payload.agent_type)
            if saved:
                api_key = saved.get_plaintext_key()
                if not payload.base_url:
                    payload.base_url = saved.base_url

    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API Key is required to test connection.",
        )

    resolved_model_id = resolve_provider_model_id(payload.provider, payload.model_id, payload.agent_type)
    res = await default_provider_manager.test_connection(
        provider=payload.provider,
        api_key=api_key,
        model_id=resolved_model_id,
        base_url=payload.base_url,
    )
    return res


@router.post(
    "/api/agents/models/discover",
    status_code=status.HTTP_200_OK,
    summary="Discover live available models for a provider API key (with caching)",
)
async def discover_agent_models(
    payload: AgentModelDiscoverRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    effective_user = _resolve_effective_user(user, x_user_id)
    api_key = payload.api_key
    base_url = payload.base_url
    if (not api_key or "..." in api_key or api_key == "********") and payload.agent_type:
        saved = default_credential_manager.get_agent_config(effective_user, payload.agent_type)
        if saved:
            api_key = saved.get_plaintext_key()
            if not base_url:
                base_url = saved.base_url

    if not api_key and payload.provider.lower().strip() != "mock":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="API Key is required to discover available models.",
        )

    try:
        return await default_provider_manager.discover_models(
            provider=payload.provider,
            api_key=api_key or "",
            base_url=base_url,
            agent_type=payload.agent_type,
            force_refresh=payload.force_refresh,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )


@router.delete(
    "/api/agents/config",
    status_code=status.HTTP_200_OK,
    summary="Delete or reset Weak Agent, Strong Agent, or all agent configurations",
)
async def delete_agent_configuration(
    agent_type: Optional[Literal["weak", "strong"]] = Query(None, description="Specific agent type to delete"),
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    effective_user = _resolve_effective_user(user, x_user_id)
    deleted = default_credential_manager.delete_agent_config(effective_user, agent_type)
    return {
        "status": "deleted" if deleted else "not_found",
        "agent_type": agent_type or "all",
    }


@router.post(
    "/api/agents/mode",
    status_code=status.HTTP_200_OK,
    summary="Configure persistent routing mode for user session (Auto, Fast, Balanced, Strong, Expert)",
)
async def set_session_mode(
    payload: SessionModeRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    target_user = payload.user_id if (user.is_admin and payload.user_id) else _resolve_effective_user(user, x_user_id)
    saved = default_credential_manager.set_session_mode(target_user, payload.mode)
    return {
        "status": "success",
        "user_id": target_user,
        "mode": saved,
        "selected_mode": saved,
    }


@router.get(
    "/api/agents/mode",
    status_code=status.HTTP_200_OK,
    summary="Get current persistent routing mode for user session",
)
async def get_session_mode(
    user_id: Optional[str] = Query(None, description="Target user ID"),
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
) -> Dict[str, Any]:
    target_user = user_id if (user.is_admin and user_id) else _resolve_effective_user(user, x_user_id)
    current = default_credential_manager.get_session_mode(target_user) or "auto"
    return {
        "user_id": target_user,
        "mode": current,
        "selected_mode": current,
    }


# ---------------------------------------------------------------------------
# 2. Real Gateway Execution Endpoints (/api/gateway)
# ---------------------------------------------------------------------------


@router.post(
    "/api/gateway/execute",
    status_code=status.HTTP_200_OK,
    summary="Classify, route, and execute prompt using the appropriate agent with fallback",
)
async def execute_gateway_prompt(
    payload: GatewayExecuteRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
    x_gateway_mode: Optional[str] = Header(None, alias="X-Gateway-Mode"),
) -> Dict[str, Any]:
    effective_user = _resolve_effective_user(user, x_user_id)
    req_mode = payload.mode
    if (not req_mode or req_mode in ("auto", "adaptive")) and x_gateway_mode:
        req_mode = x_gateway_mode
    effective_history = _inject_language_context(payload.conversation_history, payload.language, payload.prompt)
    res = await default_execution_engine.execute_prompt(
        user_id=effective_user,
        prompt=payload.prompt,
        mode=req_mode or "auto",
        conversation_history=effective_history,
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
        tools=payload.tools,
    )
    return res.to_dict()


@router.post(
    "/api/gateway/stream",
    summary="Stream real-time token execution over Server-Sent Events",
)
async def stream_gateway_prompt(
    payload: GatewayExecuteRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    x_user_id: Optional[str] = Header(None, alias="X-User-ID"),
    x_gateway_mode: Optional[str] = Header(None, alias="X-Gateway-Mode"),
):
    effective_user = _resolve_effective_user(user, x_user_id)
    req_mode = payload.mode
    if (not req_mode or req_mode in ("auto", "adaptive")) and x_gateway_mode:
        req_mode = x_gateway_mode
    effective_history = _inject_language_context(payload.conversation_history, payload.language, payload.prompt)
    generator = default_execution_engine.stream_prompt(
        user_id=effective_user,
        prompt=payload.prompt,
        mode=req_mode or "auto",
        conversation_history=effective_history,
        temperature=payload.temperature,
        max_tokens=payload.max_tokens,
    )
    return StreamingResponse(generator, media_type="text/event-stream")


@router.get(
    "/api/gateway/history",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
    summary="Retrieve execution history records",
)
async def get_gateway_history(
    limit: int = Query(50, ge=1, le=200),
) -> List[Dict[str, Any]]:
    return default_execution_engine.get_history(limit=limit)


# ---------------------------------------------------------------------------
# 3. Analytics Endpoints (/api/analytics)
# ---------------------------------------------------------------------------


@router.get(
    "/api/analytics/overview",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
    summary="Retrieve aggregated platform performance, routing distribution, and cost savings analytics",
)
async def get_analytics_overview() -> Dict[str, Any]:
    return default_execution_engine.get_analytics_overview()


@router.get(
    "/api/analytics/usage",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
    summary="Retrieve usage statistics breakdown",
)
async def get_analytics_usage() -> Dict[str, Any]:
    overview = default_execution_engine.get_analytics_overview()
    history = default_execution_engine.get_history(limit=50)
    return {
        "overview": overview,
        "recent_executions_count": len(history),
        "history": history[:15],
    }
