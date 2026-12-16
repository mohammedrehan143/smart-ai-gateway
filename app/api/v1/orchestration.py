"""Versioned API endpoints for the Intelligent AI Orchestration Engine (/api/v1/orchestration)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.api.deps import AuthenticatedUser, get_authenticated_user, get_repository, verify_gateway_auth
from app.domain.interfaces import TraceRepository
from app.orchestration.executor import (
    WorkflowAuthorizationError,
    WorkflowNotFoundError,
    default_workflow_executor,
)
from app.orchestration.models import AgentDefinition, AgentRole, generate_orch_id
from app.orchestration.planner import DynamicTaskDecomposer, WorkflowValidationError

router = APIRouter(
    prefix="/api/v1/orchestration",
    tags=["Orchestration"],
    dependencies=[Depends(verify_gateway_auth)],
)


class CustomTaskSpec(BaseModel):
    task_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    agent_role: str = Field("analysis")
    agent_id: Optional[str] = None
    dependencies: List[str] = Field(default_factory=list)
    condition: Optional[str] = None
    requires_approval: bool = False
    approval_reason: Optional[str] = None
    is_optional: bool = False
    tools: List[str] = Field(default_factory=list)
    input_data: Dict[str, Any] = Field(default_factory=dict)
    max_retries: int = Field(2, ge=0, le=5)
    timeout_s: float = Field(30.0, ge=1.0, le=300.0)


class OrchestrationPlanRequest(BaseModel):
    objective: str = Field(..., min_length=1, max_length=10000)
    max_budget_usd: float = Field(2.0, gt=0.0, le=100.0)
    max_concurrency: int = Field(4, ge=1, le=16)
    require_approval_for_sensitive: bool = True
    tasks: Optional[List[CustomTaskSpec]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    language: Optional[str] = Field(None, description="Preferred response language: en, hi, kn")


class OrchestrationExecuteRequest(OrchestrationPlanRequest):
    user_preference: str = Field("balanced", description="balanced, cost_optimized, quality_first, performance_optimized")


class ApprovalDecisionRequest(BaseModel):
    note: Optional[str] = Field(None, max_length=500)


class CustomAgentCreateRequest(BaseModel):
    agent_id: Optional[str] = None
    name: str = Field(..., min_length=1, max_length=100)
    description: str = Field(..., min_length=1, max_length=500)
    role: str = Field("custom")
    capabilities: List[str] = Field(default_factory=lambda: ["chat"])
    model_preferences: List[str] = Field(default_factory=lambda: ["balanced"])
    system_instructions: str = Field("", max_length=4000)
    available_tools: List[str] = Field(default_factory=list)
    execution_timeout_s: float = Field(30.0, ge=1.0, le=300.0)
    token_budget: int = Field(4096, ge=128, le=65536)
    cost_budget_usd: float = Field(0.50, gt=0.0, le=50.0)
    max_retries: int = Field(2, ge=0, le=5)


def _map_orch_error(exc: Exception) -> HTTPException:
    if isinstance(exc, WorkflowNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, WorkflowAuthorizationError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, WorkflowValidationError):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/plan", status_code=status.HTTP_200_OK)
async def plan_workflow(
    payload: OrchestrationPlanRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    """Decomposes an objective (or validates custom tasks) into a structured DAG without executing."""
    try:
        custom_specs = [t.model_dump() for t in payload.tasks] if payload.tasks else None
        merged_metadata = dict(payload.metadata or {})
        if payload.language:
            merged_metadata["language"] = payload.language
        plan = DynamicTaskDecomposer.plan_from_objective(
            objective=payload.objective,
            max_budget_usd=payload.max_budget_usd,
            max_concurrency=payload.max_concurrency,
            require_approval_for_sensitive=payload.require_approval_for_sensitive,
            custom_tasks=custom_specs,
            metadata=merged_metadata,
        )
        return plan.to_dict()
    except Exception as exc:
        raise _map_orch_error(exc)


@router.post("/execute", status_code=status.HTTP_200_OK)
async def execute_workflow(
    payload: OrchestrationExecuteRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
    x_offline_sync: Optional[str] = Header(None, alias="X-Offline-Sync"),
    repo: TraceRepository = Depends(get_repository),
) -> Dict[str, Any]:
    """Plans, validates, persists, and executes a multi-agent DAG workflow."""
    try:
        idem_key = idempotency_key or (payload.metadata or {}).get("idempotency_key")
        if idem_key:
            cached_resp = await repo.get_idempotency_record(str(idem_key), "/api/v1/orchestration/execute")
            if cached_resp is not None:
                return cached_resp

        custom_specs = [t.model_dump() for t in payload.tasks] if payload.tasks else None
        merged_metadata = dict(payload.metadata or {})
        if payload.language:
            merged_metadata["language"] = payload.language
        wf = await default_workflow_executor.create_and_execute(
            user_id=user.user_id,
            objective=payload.objective,
            user_preference=payload.user_preference,
            max_budget_usd=payload.max_budget_usd,
            max_concurrency=payload.max_concurrency,
            require_approval_for_sensitive=payload.require_approval_for_sensitive,
            custom_tasks=custom_specs,
            metadata=merged_metadata,
        )
        tasks = await default_workflow_executor.repo.get_tasks(wf.workflow_id)
        approvals = await default_workflow_executor.repo.get_pending_approvals(wf.workflow_id)
        out = wf.to_dict()
        out["tasks"] = [t.to_dict() for t in tasks]
        out["pending_approvals"] = [a.to_dict() for a in approvals]
        if idem_key:
            await repo.save_idempotency_record(str(idem_key), "/api/v1/orchestration/execute", out)
            if (x_offline_sync or "").lower() == "true" or merged_metadata.get("offline_sync"):
                await repo.record_offline_sync(str(idem_key), "orchestration_execute", "synced")
        return out
    except Exception as exc:
        raise _map_orch_error(exc)


@router.get("/workflows", status_code=status.HTTP_200_OK)
async def list_workflows(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    """Lists workflows owned by the authenticated user (or all for admin)."""
    target_user = None if user.is_admin else user.user_id
    items = await default_workflow_executor.repo.list_workflows(user_id=target_user, limit=limit, offset=offset)
    return {
        "items": [w.to_dict() for w in items],
        "limit": limit,
        "offset": offset,
        "count": len(items),
    }


@router.get("/workflows/{workflow_id}", status_code=status.HTTP_200_OK)
async def get_workflow(
    workflow_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        wf = await default_workflow_executor.get_authorized_workflow(workflow_id, user.user_id, is_admin=user.is_admin)
        tasks = await default_workflow_executor.repo.get_tasks(workflow_id)
        approvals = await default_workflow_executor.repo.get_pending_approvals(workflow_id)
        out = wf.to_dict()
        out["tasks"] = [t.to_dict() for t in tasks]
        out["pending_approvals"] = [a.to_dict() for a in approvals]
        return out
    except Exception as exc:
        raise _map_orch_error(exc)


@router.get("/workflows/{workflow_id}/tasks", status_code=status.HTTP_200_OK)
async def get_workflow_tasks(
    workflow_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        await default_workflow_executor.get_authorized_workflow(workflow_id, user.user_id, is_admin=user.is_admin)
        tasks = await default_workflow_executor.repo.get_tasks(workflow_id)
        return {"workflow_id": workflow_id, "tasks": [t.to_dict() for t in tasks]}
    except Exception as exc:
        raise _map_orch_error(exc)


@router.get("/workflows/{workflow_id}/trace", status_code=status.HTTP_200_OK)
async def get_workflow_trace(
    workflow_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        return await default_workflow_executor.get_trace(workflow_id, user.user_id, is_admin=user.is_admin)
    except Exception as exc:
        raise _map_orch_error(exc)


@router.post("/workflows/{workflow_id}/approve", status_code=status.HTTP_200_OK)
async def approve_workflow(
    workflow_id: str,
    payload: Optional[ApprovalDecisionRequest] = None,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        wf = await default_workflow_executor.approve_workflow(
            workflow_id, user.user_id, is_admin=user.is_admin, note=payload.note if payload else None
        )
        return wf.to_dict()
    except Exception as exc:
        raise _map_orch_error(exc)


@router.post("/workflows/{workflow_id}/reject", status_code=status.HTTP_200_OK)
async def reject_workflow(
    workflow_id: str,
    payload: Optional[ApprovalDecisionRequest] = None,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        wf = await default_workflow_executor.reject_workflow(
            workflow_id, user.user_id, is_admin=user.is_admin, note=payload.note if payload else None
        )
        return wf.to_dict()
    except Exception as exc:
        raise _map_orch_error(exc)


@router.post("/workflows/{workflow_id}/cancel", status_code=status.HTTP_200_OK)
async def cancel_workflow(
    workflow_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        wf = await default_workflow_executor.cancel_workflow(workflow_id, user.user_id, is_admin=user.is_admin)
        return wf.to_dict()
    except Exception as exc:
        raise _map_orch_error(exc)


@router.post("/workflows/{workflow_id}/retry", status_code=status.HTTP_200_OK)
async def retry_workflow(
    workflow_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        wf = await default_workflow_executor.retry_workflow(workflow_id, user.user_id, is_admin=user.is_admin)
        return wf.to_dict()
    except Exception as exc:
        raise _map_orch_error(exc)


@router.post("/workflows/{workflow_id}/resume", status_code=status.HTTP_200_OK)
async def resume_workflow(
    workflow_id: str,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        wf = await default_workflow_executor.resume_workflow(workflow_id, user.user_id, is_admin=user.is_admin)
        return wf.to_dict()
    except Exception as exc:
        raise _map_orch_error(exc)


@router.get("/agents", status_code=status.HTTP_200_OK)
async def list_orchestration_agents(
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    builtins = default_workflow_executor.agent_registry.list_agents(user_id=user.user_id)
    customs = await default_workflow_executor.repo.list_custom_agents(user_id=user.user_id)
    seen = {a.agent_id: a.to_dict() for a in builtins}
    for c in customs:
        default_workflow_executor.agent_registry.register_agent(c)
        seen[c.agent_id] = c.to_dict()
    return {"agents": list(seen.values()), "count": len(seen)}


@router.post("/agents", status_code=status.HTTP_201_CREATED)
async def register_custom_agent(
    payload: CustomAgentCreateRequest,
    user: AuthenticatedUser = Depends(get_authenticated_user),
) -> Dict[str, Any]:
    try:
        role = AgentRole(payload.role.lower())
    except ValueError:
        role = AgentRole.CUSTOM

    agent = AgentDefinition(
        agent_id=payload.agent_id or generate_orch_id("agent"),
        name=payload.name,
        description=payload.description,
        role=role,
        capabilities=payload.capabilities,
        model_preferences=payload.model_preferences,
        system_instructions=payload.system_instructions,
        available_tools=payload.available_tools,
        execution_timeout_s=payload.execution_timeout_s,
        token_budget=payload.token_budget,
        cost_budget_usd=payload.cost_budget_usd,
        max_retries=payload.max_retries,
        is_custom=True,
        owner_user_id=user.user_id,
    )
    default_workflow_executor.agent_registry.register_agent(agent)
    await default_workflow_executor.repo.save_custom_agent(agent)
    return {"status": "registered", "agent": agent.to_dict()}
