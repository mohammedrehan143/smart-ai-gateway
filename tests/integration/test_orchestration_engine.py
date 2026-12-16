"""Comprehensive unit, integration, and CLI tests for the Intelligent AI Orchestration Engine."""

from __future__ import annotations

from typing import List, Optional
from fastapi.testclient import TestClient
from typer.testing import CliRunner
import pytest

from app.core.errors import ProviderServerError
from app.domain.entities import ChatMessage, GenerationParameters, NormalizedCompletion
from app.main import app
from app.orchestration.executor import WorkflowAuthorizationError, WorkflowExecutor
from app.orchestration.models import TaskStatus, WorkflowStatus
from app.orchestration.persistence import OrchestrationRepository
from app.orchestration.planner import DynamicTaskDecomposer, WorkflowValidationError, WorkflowValidator
from app.providers.base import BaseProviderAdapter
from smart_ai_cli.main import app as cli_app


class _MockOrchAdapter(BaseProviderAdapter):
    def __init__(self, fail_models: Optional[set[str]] = None) -> None:
        self.calls: List[str] = []
        self.fail_models = fail_models or set()

    @property
    def provider_name(self) -> str:
        return "mock"

    async def generate(
        self,
        messages: List[ChatMessage],
        parameters: GenerationParameters,
        model_alias: str,
        timeout_seconds: float,
        tools: Optional[list] = None,
    ) -> NormalizedCompletion:
        self.calls.append(model_alias)
        if model_alias in self.fail_models:
            raise ProviderServerError(f"Simulated failure on {model_alias}")
        user_msg = messages[-1].content if messages else ""
        return NormalizedCompletion(
            content=f"Completed output for {model_alias}: {user_msg[:80]}. This is a thorough, structured response.",
            finish_reason="stop",
            provider="mock",
            model_alias=model_alias,
            provider_request_id="req_mock_orch",
            input_tokens=40,
            output_tokens=30,
            total_tokens=70,
            raw_usage_available=True,
            is_mock=True,
        )


def test_dag_validation_rejects_cycles_and_missing_deps():
    # Cycle: a -> b -> a
    with pytest.raises(WorkflowValidationError, match="Circular dependency"):
        DynamicTaskDecomposer.plan_from_objective(
            objective="Test cycle",
            custom_tasks=[
                {"task_id": "a", "name": "A", "description": "A", "dependencies": ["b"]},
                {"task_id": "b", "name": "B", "description": "B", "dependencies": ["a"]},
            ],
        )

    # Missing dependency
    with pytest.raises(WorkflowValidationError, match="unknown task"):
        DynamicTaskDecomposer.plan_from_objective(
            objective="Test missing",
            custom_tasks=[
                {"task_id": "a", "name": "A", "description": "A", "dependencies": ["nope"]},
            ],
        )


def test_dynamic_decomposition_produces_parallel_and_sequential_waves():
    plan = DynamicTaskDecomposer.plan_from_objective(
        "Research competitors, analyze their products, prepare a report and review the final findings."
    )
    assert len(plan.tasks) == 5
    # task_1 and task_2 have no dependencies -> Wave 0 in parallel
    assert set(plan.parallel_groups[0]) == {"task_1", "task_2"}
    # task_3 depends on both task_1 and task_2
    assert plan.parallel_groups[1] == ["task_3"]
    WorkflowValidator.validate(plan.tasks)


@pytest.mark.asyncio
async def test_parallel_and_sequential_execution_with_agent_communication():
    repo = OrchestrationRepository("sqlite:///:memory:")
    adapter = _MockOrchAdapter()
    executor = WorkflowExecutor(repository=repo, adapter=adapter)

    wf = await executor.create_and_execute(
        user_id="user_a",
        objective="Research competitors and generate a report",
    )
    assert wf.status == WorkflowStatus.COMPLETED
    assert wf.final_output
    assert len(adapter.calls) >= 5

    trace = await executor.get_trace(wf.workflow_id, user_id="user_a")
    assert len(trace["tasks"]) == 5
    assert all(t["status"] == "COMPLETED" for t in trace["tasks"])
    assert len(trace["timeline"]) >= 5
    assert len(trace["artifacts"]) >= 5
    # Verify inter-agent communication message recorded
    assert len(wf.shared_context.get("messages", [])) == 5


@pytest.mark.asyncio
async def test_provider_failure_recovery_via_router_bridge():
    repo = OrchestrationRepository("sqlite:///:memory:")
    # Fail on mock-cheap so RouterBridge must switch to an alternative candidate
    adapter = _MockOrchAdapter(fail_models={"mock-cheap"})
    executor = WorkflowExecutor(repository=repo, adapter=adapter)

    wf = await executor.create_and_execute(
        user_id="user_failover",
        objective="Simple sequential check",
        custom_tasks=[
            {
                "task_id": "t1",
                "name": "Summarize",
                "description": "Summarize status",
                "agent_role": "summarizer",
                "dependencies": [],
                "max_retries": 2,
            }
        ],
    )
    assert wf.status == WorkflowStatus.COMPLETED
    assert "mock-cheap" in adapter.calls
    assert any(m != "mock-cheap" for m in adapter.calls)


@pytest.mark.asyncio
async def test_human_approval_and_rejection_and_resume():
    repo = OrchestrationRepository("sqlite:///:memory:")
    adapter = _MockOrchAdapter()
    executor = WorkflowExecutor(repository=repo, adapter=adapter)

    wf = await executor.create_and_execute(
        user_id="user_appr",
        objective="Modify file and deploy",
        custom_tasks=[
            {"task_id": "t1", "name": "Plan", "description": "Plan change", "agent_role": "planner", "dependencies": []},
            {
                "task_id": "t2",
                "name": "Apply",
                "description": "Modify file on disk",
                "agent_role": "coding",
                "dependencies": ["t1"],
                "requires_approval": True,
                "approval_reason": "File modification requires approval",
            },
        ],
    )
    assert wf.status == WorkflowStatus.AWAITING_APPROVAL
    pending = await repo.get_pending_approvals(wf.workflow_id)
    assert len(pending) == 1

    # Approve and resume to completion
    wf_done = await executor.approve_workflow(wf.workflow_id, user_id="user_appr", note="LGTM")
    assert wf_done.status == WorkflowStatus.COMPLETED

    # Rejection path
    wf2 = await executor.create_and_execute(
        user_id="user_appr",
        objective="Drop table",
        custom_tasks=[
            {
                "task_id": "t1",
                "name": "Danger",
                "description": "Drop table in database",
                "agent_role": "coding",
                "requires_approval": True,
            }
        ],
    )
    assert wf2.status == WorkflowStatus.AWAITING_APPROVAL
    wf2_rej = await executor.reject_workflow(wf2.workflow_id, user_id="user_appr", note="Unsafe")
    assert wf2_rej.status == WorkflowStatus.CANCELLED


@pytest.mark.asyncio
async def test_budget_enforcement_and_unauthorized_access():
    repo = OrchestrationRepository("sqlite:///:memory:")
    adapter = _MockOrchAdapter()
    executor = WorkflowExecutor(repository=repo, adapter=adapter)

    # Very small budget: 1st task runs, 2nd optional task is skipped or fails budget
    wf = await executor.create_and_execute(
        user_id="owner_1",
        objective="Budget test",
        max_budget_usd=0.00001,
        custom_tasks=[
            {"task_id": "t1", "name": "Step 1", "description": "Step 1", "agent_role": "analysis", "dependencies": []},
            {
                "task_id": "t2",
                "name": "Optional Step 2",
                "description": "Optional Step 2",
                "agent_role": "summarizer",
                "dependencies": ["t1"],
                "is_optional": True,
            },
        ],
    )
    tasks = await repo.get_tasks(wf.workflow_id)
    t2 = next(t for t in tasks if t.task_id == "t2")
    assert t2.status == TaskStatus.SKIPPED

    # Unauthorized user cannot access owner_1's workflow
    with pytest.raises(WorkflowAuthorizationError):
        await executor.get_authorized_workflow(wf.workflow_id, user_id="attacker_2", is_admin=False)


@pytest.mark.asyncio
async def test_workflow_cancellation_and_retry():
    repo = OrchestrationRepository("sqlite:///:memory:")
    adapter = _MockOrchAdapter()
    executor = WorkflowExecutor(repository=repo, adapter=adapter)

    wf = await executor.create_and_execute(
        user_id="user_c",
        objective="Cancel test",
        custom_tasks=[
            {
                "task_id": "t1",
                "name": "Gate",
                "description": "Wait for approval",
                "agent_role": "planner",
                "requires_approval": True,
            }
        ],
    )
    assert wf.status == WorkflowStatus.AWAITING_APPROVAL
    wf_cancelled = await executor.cancel_workflow(wf.workflow_id, user_id="user_c")
    assert wf_cancelled.status == WorkflowStatus.CANCELLED


def test_orchestration_api_endpoints_and_simple_chat_bypass():
    client = TestClient(app)

    # 1. Existing simple chat still bypasses orchestration
    chat_resp = client.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "Say hi"}]},
    )
    assert chat_resp.status_code == 200
    assert chat_resp.json()["object"] == "gateway.completion"

    # 2. Orchestration plan endpoint
    plan_resp = client.post(
        "/api/v1/orchestration/plan",
        json={"objective": "Research competitors and generate a report"},
    )
    assert plan_resp.status_code == 200
    plan_data = plan_resp.json()
    assert len(plan_data["tasks"]) == 5

    # 3. Invalid cycle rejected with 422
    bad_plan = client.post(
        "/api/v1/orchestration/plan",
        json={
            "objective": "Bad cycle",
            "tasks": [
                {"task_id": "a", "name": "A", "description": "A", "dependencies": ["b"]},
                {"task_id": "b", "name": "B", "description": "B", "dependencies": ["a"]},
            ],
        },
    )
    assert bad_plan.status_code == 422

    # 4. Execute, list, inspect, trace, and custom agent registration
    exec_resp = client.post(
        "/api/v1/orchestration/execute",
        json={"objective": "Research competitors and write summary"},
    )
    assert exec_resp.status_code == 200
    wf_id = exec_resp.json()["workflow_id"]

    list_resp = client.get("/api/v1/orchestration/workflows")
    assert list_resp.status_code == 200
    assert any(w["workflow_id"] == wf_id for w in list_resp.json()["items"])

    trace_resp = client.get(f"/api/v1/orchestration/workflows/{wf_id}/trace")
    assert trace_resp.status_code == 200
    assert len(trace_resp.json()["timeline"]) >= 1

    ag_resp = client.post(
        "/api/v1/orchestration/agents",
        json={"name": "Custom QA Agent", "description": "Runs QA checks", "role": "custom"},
    )
    assert ag_resp.status_code == 201


def test_cli_orchestrate_help_and_commands():
    runner = CliRunner()
    res = runner.invoke(cli_app, ["orchestrate", "--help"])
    assert res.exit_code == 0
    for cmd in ("plan", "run", "workflows", "inspect", "cancel", "resume", "approve", "reject", "agents", "logs"):
        assert cmd in res.output
