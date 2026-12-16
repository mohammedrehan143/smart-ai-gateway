"""Core domain models, enums, and schemas for the Intelligent AI Orchestration Engine."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional


def generate_orch_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class TaskStatus(str, Enum):
    PENDING = "PENDING"
    READY = "READY"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RETRYING = "RETRYING"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


class WorkflowStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class AgentRole(str, Enum):
    PLANNER = "planner"
    RESEARCH = "research"
    CODING = "coding"
    ANALYSIS = "analysis"
    WRITER = "writer"
    REVIEWER = "reviewer"
    SUMMARIZER = "summarizer"
    CUSTOM = "custom"


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


@dataclass
class AgentDefinition:
    """Configurable agent specification backed by existing gateway routing & providers."""

    agent_id: str
    name: str
    description: str
    role: AgentRole
    capabilities: List[str] = field(default_factory=list)
    model_preferences: List[str] = field(default_factory=list)
    system_instructions: str = ""
    available_tools: List[str] = field(default_factory=list)
    input_schema: Dict[str, Any] = field(default_factory=dict)
    output_schema: Dict[str, Any] = field(default_factory=dict)
    execution_timeout_s: float = 30.0
    token_budget: int = 4096
    cost_budget_usd: float = 0.50
    max_retries: int = 2
    is_custom: bool = False
    owner_user_id: Optional[str] = None
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "name": self.name,
            "description": self.description,
            "role": self.role.value,
            "capabilities": self.capabilities,
            "model_preferences": self.model_preferences,
            "system_instructions": self.system_instructions,
            "available_tools": self.available_tools,
            "input_schema": self.input_schema,
            "output_schema": self.output_schema,
            "execution_timeout_s": self.execution_timeout_s,
            "token_budget": self.token_budget,
            "cost_budget_usd": self.cost_budget_usd,
            "max_retries": self.max_retries,
            "is_custom": self.is_custom,
            "owner_user_id": self.owner_user_id,
            "created_at": self.created_at,
        }


@dataclass
class AgentMessage:
    """Structured inter-agent message passed through workflow state."""

    message_id: str = field(default_factory=lambda: generate_orch_id("msg"))
    sender_agent: str = ""
    recipient_agent: str = ""
    task_id: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    artifact_refs: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "message_id": self.message_id,
            "sender_agent": self.sender_agent,
            "recipient_agent": self.recipient_agent,
            "task_id": self.task_id,
            "payload": self.payload,
            "artifact_refs": self.artifact_refs,
            "metadata": self.metadata,
            "timestamp": self.timestamp,
        }


@dataclass
class WorkflowTask:
    """Single executable node in a DAG workflow."""

    task_id: str
    name: str
    description: str
    agent_role: AgentRole
    agent_id: str = ""
    workflow_id: str = ""
    dependencies: List[str] = field(default_factory=list)
    status: TaskStatus = TaskStatus.PENDING
    condition: Optional[str] = None
    requires_approval: bool = False
    approval_reason: Optional[str] = None
    is_optional: bool = False
    tools: List[str] = field(default_factory=list)
    input_data: Dict[str, Any] = field(default_factory=dict)
    output_data: Optional[Dict[str, Any]] = None
    selected_model: Optional[str] = None
    selected_provider: Optional[str] = None
    routing_reason: Optional[str] = None
    tokens_used: int = 0
    estimated_cost: float = 0.0
    retry_count: int = 0
    max_retries: int = 2
    timeout_s: float = 30.0
    error: Optional[str] = None
    started_at: Optional[float] = None
    completed_at: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "workflow_id": self.workflow_id,
            "name": self.name,
            "description": self.description,
            "agent_role": self.agent_role.value,
            "agent_id": self.agent_id,
            "dependencies": self.dependencies,
            "status": self.status.value,
            "condition": self.condition,
            "requires_approval": self.requires_approval,
            "approval_reason": self.approval_reason,
            "is_optional": self.is_optional,
            "tools": self.tools,
            "input_data": self.input_data,
            "output_data": self.output_data,
            "selected_model": self.selected_model,
            "selected_provider": self.selected_provider,
            "routing_reason": self.routing_reason,
            "tokens_used": self.tokens_used,
            "estimated_cost": round(self.estimated_cost, 6),
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "timeout_s": self.timeout_s,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


@dataclass
class WorkflowDefinition:
    """Validated DAG workflow plan."""

    workflow_id: str
    objective: str
    tasks: List[WorkflowTask]
    complexity: str = "MODERATE"
    rationale: str = ""
    parallel_groups: List[List[str]] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    max_budget_usd: float = 2.0
    max_concurrency: int = 4
    max_replan_iterations: int = 2
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "objective": self.objective,
            "complexity": self.complexity,
            "rationale": self.rationale,
            "parallel_groups": self.parallel_groups,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "max_budget_usd": self.max_budget_usd,
            "max_concurrency": self.max_concurrency,
            "max_replan_iterations": self.max_replan_iterations,
            "tasks": [t.to_dict() for t in self.tasks],
            "metadata": self.metadata,
        }


@dataclass
class WorkflowRecord:
    """Persisted workflow execution state."""

    workflow_id: str
    user_id: str
    objective: str
    status: WorkflowStatus = WorkflowStatus.PENDING
    complexity: str = "MODERATE"
    plan_json: Dict[str, Any] = field(default_factory=dict)
    shared_context: Dict[str, Any] = field(default_factory=dict)
    final_output: Optional[str] = None
    total_tokens: int = 0
    total_cost_usd: float = 0.0
    max_budget_usd: float = 2.0
    replan_count: int = 0
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    completed_at: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "user_id": self.user_id,
            "objective": self.objective,
            "status": self.status.value,
            "complexity": self.complexity,
            "plan": self.plan_json,
            "shared_context": self.shared_context,
            "final_output": self.final_output,
            "total_tokens": self.total_tokens,
            "total_cost_usd": round(self.total_cost_usd, 6),
            "max_budget_usd": self.max_budget_usd,
            "replan_count": self.replan_count,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "completed_at": self.completed_at,
        }


@dataclass
class ApprovalRequest:
    """Human-in-the-loop approval checkpoint."""

    approval_id: str
    workflow_id: str
    task_id: str
    user_id: str
    reason: str
    action_summary: str
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: Optional[str] = None
    decision_note: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    decided_at: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "user_id": self.user_id,
            "reason": self.reason,
            "action_summary": self.action_summary,
            "status": self.status.value,
            "decided_by": self.decided_by,
            "decision_note": self.decision_note,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
        }


@dataclass
class ExecutionLogEntry:
    """Structured orchestration execution trace event."""

    log_id: str
    workflow_id: str
    task_id: Optional[str]
    event_type: str
    message: str
    agent_id: Optional[str] = None
    model_alias: Optional[str] = None
    provider: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "log_id": self.log_id,
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "event_type": self.event_type,
            "message": self.message,
            "agent_id": self.agent_id,
            "model_alias": self.model_alias,
            "provider": self.provider,
            "metadata": self.metadata,
            "timestamp": self.timestamp,
        }


@dataclass
class ArtifactRecord:
    """Output artifact produced by an orchestration task."""

    artifact_id: str
    workflow_id: str
    task_id: str
    name: str
    content_type: str
    content: str
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "name": self.name,
            "content_type": self.content_type,
            "content": self.content,
            "created_at": self.created_at,
        }
