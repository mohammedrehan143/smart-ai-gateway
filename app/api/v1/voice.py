"""Lightweight, stateless-friendly voice session control endpoints for Render Free."""

from __future__ import annotations

import time
import uuid
from collections import OrderedDict
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import AuthenticatedUser, get_authenticated_user, verify_gateway_auth

router = APIRouter(prefix="/v1/voice", tags=["Voice Session Control"])

_MAX_SESSIONS = 1000
_SESSION_TTL_SECONDS = 3600 * 4  # 4 hours
_sessions: "OrderedDict[str, dict]" = OrderedDict()


class VoiceSessionCreateRequest(BaseModel):
    language: Literal["en", "hi"] = Field("en", description="Voice language: en or hi")


class VoiceLanguageUpdateRequest(BaseModel):
    language: Literal["en", "hi"] = Field(..., description="Voice language: en or hi")


class VoiceSessionResponse(BaseModel):
    session_id: str
    status: Literal["pending_browser", "active", "stopped"]
    active: bool
    language: Literal["en", "hi"]
    created_at: float
    updated_at: float


def _prune_sessions(now: Optional[float] = None) -> None:
    current = now if now is not None else time.time()
    expired = [
        sid
        for sid, data in _sessions.items()
        if (current - data["updated_at"]) > _SESSION_TTL_SECONDS
    ]
    for sid in expired:
        _sessions.pop(sid, None)
    while len(_sessions) >= _MAX_SESSIONS:
        _sessions.popitem(last=False)


def _get_owned_session(session_id: str, user: AuthenticatedUser) -> dict:
    _prune_sessions()
    session = _sessions.get(session_id)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"type": "not_found", "message": "Voice session not found or expired.", "retryable": False}},
        )
    if session["user_id"] != user.user_id and not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error": {"type": "forbidden", "message": "Access denied for this voice session.", "retryable": False}},
        )
    return session


def _to_response(session: dict) -> VoiceSessionResponse:
    return VoiceSessionResponse(
        session_id=session["session_id"],
        status=session["status"],
        active=session["active"],
        language=session["language"],
        created_at=session["created_at"],
        updated_at=session["updated_at"],
    )


@router.post(
    "/sessions",
    response_model=VoiceSessionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_gateway_auth)],
)
async def create_voice_session(
    payload: Optional[VoiceSessionCreateRequest] = None,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> VoiceSessionResponse:
    """Create an opaque browser voice control session (no audio or API key stored)."""
    now = time.time()
    _prune_sessions(now)
    session_id = uuid.uuid4().hex
    lang = payload.language if payload else "en"
    record = {
        "session_id": session_id,
        "user_id": user.user_id,
        "status": "pending_browser",
        "active": True,
        "language": lang,
        "created_at": now,
        "updated_at": now,
    }
    _sessions[session_id] = record
    return _to_response(record)


@router.get(
    "/sessions/{session_id}",
    response_model=VoiceSessionResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def get_voice_session(
    session_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> VoiceSessionResponse:
    """Return current control state for a voice session."""
    session = _get_owned_session(session_id, user)
    return _to_response(session)


@router.post(
    "/sessions/{session_id}/activate",
    response_model=VoiceSessionResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def activate_voice_session(
    session_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> VoiceSessionResponse:
    """Mark a browser voice session as active after user confirms microphone."""
    session = _get_owned_session(session_id, user)
    session["status"] = "active"
    session["active"] = True
    session["updated_at"] = time.time()
    return _to_response(session)


@router.post(
    "/sessions/{session_id}/stop",
    response_model=VoiceSessionResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def stop_voice_session(
    session_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> VoiceSessionResponse:
    """Stop an active voice session via secure session control."""
    session = _get_owned_session(session_id, user)
    session["status"] = "stopped"
    session["active"] = False
    session["updated_at"] = time.time()
    return _to_response(session)


@router.post(
    "/sessions/{session_id}/language",
    response_model=VoiceSessionResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def update_voice_session_language(
    session_id: str,
    payload: VoiceLanguageUpdateRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> VoiceSessionResponse:
    """Update the language of an active voice session."""
    session = _get_owned_session(session_id, user)
    session["language"] = payload.language
    session["updated_at"] = time.time()
    return _to_response(session)
