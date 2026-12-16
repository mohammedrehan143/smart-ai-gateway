"""Platform endpoints for Multilingual registry, Impact Dashboard, User Validation Feedback, Offline Sync, and Plans."""

from __future__ import annotations

import time
from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field

from app.api.deps import get_repository, verify_gateway_auth
from app.core.plans import get_configured_plans
from app.domain.interfaces import TraceRepository
from app.domain.multilingual import SUPPORTED_LANGUAGES

router = APIRouter(prefix="/api/v1", tags=["Platform"])


class FeedbackSubmission(BaseModel):
    participant_id: str = Field(..., min_length=1, max_length=100)
    user_category: str = Field(..., min_length=1, max_length=100)
    task_attempted: str = Field(..., min_length=1, max_length=300)
    completed: bool
    time_taken_sec: Optional[float] = Field(None, ge=0.0)
    problems_encountered: Optional[str] = Field("", max_length=2000)
    feedback_text: Optional[str] = Field("", max_length=2000)
    rating: int = Field(..., ge=1, le=5)
    suggested_improvement: Optional[str] = Field("", max_length=2000)


class OfflineSyncAckRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=1, max_length=200)
    request_type: str = Field("chat", max_length=64)
    status: str = Field("synced", max_length=32)


@router.get("/languages", status_code=status.HTTP_200_OK)
async def list_supported_languages() -> Dict[str, Any]:
    """Lists supported languages for the multilingual AI gateway."""
    return {
        "languages": [
            {
                "code": p.code,
                "name": p.name,
                "native_name": p.native_name,
                "bcp47": p.bcp47,
            }
            for p in SUPPORTED_LANGUAGES.values()
        ]
    }


@router.get(
    "/impact/metrics",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def get_impact_dashboard_metrics(
    since_hours: Optional[float] = Query(None, gt=0.0, description="Optional lookback window in hours"),
    repo: TraceRepository = Depends(get_repository),
) -> Dict[str, Any]:
    """Returns measurable impact metrics computed from real database records."""
    since_ts = (time.time() - since_hours * 3600.0) if since_hours else None
    return await repo.get_impact_metrics(since_timestamp=since_ts)


@router.post(
    "/feedback",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_gateway_auth)],
)
async def submit_user_feedback(
    payload: FeedbackSubmission,
    repo: TraceRepository = Depends(get_repository),
) -> Dict[str, Any]:
    """Records real-user validation feedback."""
    record = await repo.save_user_feedback(payload.model_dump())
    return {"status": "recorded", "feedback": record}


@router.get(
    "/feedback",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def list_user_feedback(
    limit: int = Query(100, ge=1, le=500),
    repo: TraceRepository = Depends(get_repository),
) -> Dict[str, Any]:
    """Lists recorded real-user validation feedback."""
    items = await repo.list_user_feedback(limit=limit)
    return {"total": len(items), "items": items}


@router.post(
    "/offline/sync-ack",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(verify_gateway_auth)],
)
async def acknowledge_offline_sync(
    payload: OfflineSyncAckRequest,
    repo: TraceRepository = Depends(get_repository),
) -> Dict[str, Any]:
    """Records an offline-queued request synchronization event for impact telemetry."""
    await repo.record_offline_sync(payload.idempotency_key, payload.request_type, payload.status)
    return {"status": "recorded", "idempotency_key": payload.idempotency_key}


@router.get("/plans", status_code=status.HTTP_200_OK)
async def get_monetization_plans() -> Dict[str, Any]:
    """Returns configurable subscription tiers and billing readiness status."""
    return get_configured_plans()
