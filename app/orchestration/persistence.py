"""Isolated SQLite persistence for the Intelligent AI Orchestration Engine."""

from __future__ import annotations

import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncGenerator, List, Optional
import aiosqlite

from app.core.config import settings
from app.orchestration.models import (
    AgentDefinition,
    AgentRole,
    ApprovalRequest,
    ApprovalStatus,
    ArtifactRecord,
    ExecutionLogEntry,
    TaskStatus,
    WorkflowRecord,
    WorkflowStatus,
    WorkflowTask,
)


class OrchestrationRepository:
    """Asynchronous SQLite repository for orchestration workflows, tasks, approvals, logs, and artifacts."""

    def __init__(self, database_url: Optional[str] = None) -> None:
        raw_url = database_url or settings.DATABASE_URL
        self.db_path = raw_url.replace("sqlite:///", "")
        self._shared_conn: Optional[aiosqlite.Connection] = None
        self._initialized = False
        if self.db_path != ":memory:" and not self.db_path.startswith("file:"):
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def _get_conn(self) -> AsyncGenerator[aiosqlite.Connection, None]:
        if self.db_path == ":memory:":
            if self._shared_conn is None:
                self._shared_conn = await aiosqlite.connect(":memory:")
                self._shared_conn.row_factory = aiosqlite.Row
            yield self._shared_conn
        else:
            async with aiosqlite.connect(self.db_path) as conn:
                conn.row_factory = aiosqlite.Row
                yield conn

    async def initialize(self) -> None:
        if self._initialized and self.db_path == ":memory:":
            return
        async with self._get_conn() as conn:
            if self.db_path != ":memory:":
                await conn.execute("PRAGMA journal_mode=WAL;")
                await conn.execute("PRAGMA busy_timeout=5000;")
                await conn.execute("PRAGMA synchronous=NORMAL;")
            await conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS orchestration_workflows (
                    workflow_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    objective TEXT NOT NULL,
                    status TEXT NOT NULL,
                    complexity TEXT,
                    plan_json TEXT,
                    shared_context_json TEXT,
                    final_output TEXT,
                    total_tokens INTEGER DEFAULT 0,
                    total_cost_usd REAL DEFAULT 0.0,
                    max_budget_usd REAL DEFAULT 2.0,
                    replan_count INTEGER DEFAULT 0,
                    error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    completed_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_orch_wf_user ON orchestration_workflows(user_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS orchestration_tasks (
                    workflow_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL,
                    agent_role TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    dependencies_json TEXT,
                    status TEXT NOT NULL,
                    condition TEXT,
                    requires_approval INTEGER DEFAULT 0,
                    approval_reason TEXT,
                    is_optional INTEGER DEFAULT 0,
                    tools_json TEXT,
                    input_data_json TEXT,
                    output_data_json TEXT,
                    selected_model TEXT,
                    selected_provider TEXT,
                    routing_reason TEXT,
                    tokens_used INTEGER DEFAULT 0,
                    estimated_cost REAL DEFAULT 0.0,
                    retry_count INTEGER DEFAULT 0,
                    max_retries INTEGER DEFAULT 2,
                    timeout_s REAL DEFAULT 30.0,
                    error TEXT,
                    started_at REAL,
                    completed_at REAL,
                    PRIMARY KEY (workflow_id, task_id)
                );
                CREATE INDEX IF NOT EXISTS idx_orch_tasks_wf ON orchestration_tasks(workflow_id);

                CREATE TABLE IF NOT EXISTS orchestration_agents (
                    agent_id TEXT PRIMARY KEY,
                    owner_user_id TEXT,
                    name TEXT NOT NULL,
                    description TEXT,
                    role TEXT NOT NULL,
                    capabilities_json TEXT,
                    model_preferences_json TEXT,
                    system_instructions TEXT,
                    available_tools_json TEXT,
                    input_schema_json TEXT,
                    output_schema_json TEXT,
                    execution_timeout_s REAL DEFAULT 30.0,
                    token_budget INTEGER DEFAULT 4096,
                    cost_budget_usd REAL DEFAULT 0.50,
                    max_retries INTEGER DEFAULT 2,
                    is_custom INTEGER DEFAULT 1,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS orchestration_approvals (
                    approval_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    action_summary TEXT NOT NULL,
                    status TEXT NOT NULL,
                    decided_by TEXT,
                    decision_note TEXT,
                    created_at REAL NOT NULL,
                    decided_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_orch_app_wf ON orchestration_approvals(workflow_id);

                CREATE TABLE IF NOT EXISTS orchestration_execution_logs (
                    log_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    task_id TEXT,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    agent_id TEXT,
                    model_alias TEXT,
                    provider TEXT,
                    metadata_json TEXT,
                    timestamp REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_orch_logs_wf ON orchestration_execution_logs(workflow_id, timestamp ASC);

                CREATE TABLE IF NOT EXISTS orchestration_artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    workflow_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_orch_art_wf ON orchestration_artifacts(workflow_id);
                """
            )
            await conn.commit()
            self._initialized = True

    async def save_workflow(self, wf: WorkflowRecord) -> None:
        await self.initialize()
        async with self._get_conn() as conn:
            await conn.execute(
                """
                INSERT INTO orchestration_workflows (
                    workflow_id, user_id, objective, status, complexity,
                    plan_json, shared_context_json, final_output,
                    total_tokens, total_cost_usd, max_budget_usd, replan_count,
                    error, created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(workflow_id) DO UPDATE SET
                    status=excluded.status,
                    plan_json=excluded.plan_json,
                    shared_context_json=excluded.shared_context_json,
                    final_output=excluded.final_output,
                    total_tokens=excluded.total_tokens,
                    total_cost_usd=excluded.total_cost_usd,
                    replan_count=excluded.replan_count,
                    error=excluded.error,
                    updated_at=excluded.updated_at,
                    completed_at=excluded.completed_at
                """,
                (
                    wf.workflow_id,
                    wf.user_id,
                    wf.objective,
                    wf.status.value,
                    wf.complexity,
                    json.dumps(wf.plan_json),
                    json.dumps(wf.shared_context),
                    wf.final_output,
                    wf.total_tokens,
                    wf.total_cost_usd,
                    wf.max_budget_usd,
                    wf.replan_count,
                    wf.error,
                    wf.created_at,
                    time.time(),
                    wf.completed_at,
                ),
            )
            await conn.commit()

    async def save_tasks(self, tasks: List[WorkflowTask]) -> None:
        await self.initialize()
        async with self._get_conn() as conn:
            for t in tasks:
                await conn.execute(
                    """
                    INSERT INTO orchestration_tasks (
                        workflow_id, task_id, name, description, agent_role, agent_id,
                        dependencies_json, status, condition, requires_approval, approval_reason,
                        is_optional, tools_json, input_data_json, output_data_json,
                        selected_model, selected_provider, routing_reason,
                        tokens_used, estimated_cost, retry_count, max_retries, timeout_s,
                        error, started_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workflow_id, task_id) DO UPDATE SET
                        status=excluded.status,
                        dependencies_json=excluded.dependencies_json,
                        output_data_json=excluded.output_data_json,
                        selected_model=excluded.selected_model,
                        selected_provider=excluded.selected_provider,
                        routing_reason=excluded.routing_reason,
                        tokens_used=excluded.tokens_used,
                        estimated_cost=excluded.estimated_cost,
                        retry_count=excluded.retry_count,
                        error=excluded.error,
                        started_at=excluded.started_at,
                        completed_at=excluded.completed_at
                    """,
                    (
                        t.workflow_id,
                        t.task_id,
                        t.name,
                        t.description,
                        t.agent_role.value,
                        t.agent_id,
                        json.dumps(t.dependencies),
                        t.status.value,
                        t.condition,
                        1 if t.requires_approval else 0,
                        t.approval_reason,
                        1 if t.is_optional else 0,
                        json.dumps(t.tools),
                        json.dumps(t.input_data),
                        json.dumps(t.output_data) if t.output_data is not None else None,
                        t.selected_model,
                        t.selected_provider,
                        t.routing_reason,
                        t.tokens_used,
                        t.estimated_cost,
                        t.retry_count,
                        t.max_retries,
                        t.timeout_s,
                        t.error,
                        t.started_at,
                        t.completed_at,
                    ),
                )
            await conn.commit()

    async def get_workflow(self, workflow_id: str) -> Optional[WorkflowRecord]:
        await self.initialize()
        async with self._get_conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM orchestration_workflows WHERE workflow_id = ?",
                (workflow_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return WorkflowRecord(
                workflow_id=row["workflow_id"],
                user_id=row["user_id"],
                objective=row["objective"],
                status=WorkflowStatus(row["status"]),
                complexity=row["complexity"] or "MODERATE",
                plan_json=json.loads(row["plan_json"] or "{}"),
                shared_context=json.loads(row["shared_context_json"] or "{}"),
                final_output=row["final_output"],
                total_tokens=row["total_tokens"] or 0,
                total_cost_usd=row["total_cost_usd"] or 0.0,
                max_budget_usd=row["max_budget_usd"] or 2.0,
                replan_count=row["replan_count"] or 0,
                error=row["error"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                completed_at=row["completed_at"],
            )

    async def list_workflows(
        self,
        user_id: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> List[WorkflowRecord]:
        await self.initialize()
        async with self._get_conn() as conn:
            if user_id:
                cursor = await conn.execute(
                    """
                    SELECT * FROM orchestration_workflows
                    WHERE user_id = ?
                    ORDER BY created_at DESC LIMIT ? OFFSET ?
                    """,
                    (user_id, limit, offset),
                )
            else:
                cursor = await conn.execute(
                    "SELECT * FROM orchestration_workflows ORDER BY created_at DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                )
            rows = await cursor.fetchall()
            return [
                WorkflowRecord(
                    workflow_id=r["workflow_id"],
                    user_id=r["user_id"],
                    objective=r["objective"],
                    status=WorkflowStatus(r["status"]),
                    complexity=r["complexity"] or "MODERATE",
                    plan_json=json.loads(r["plan_json"] or "{}"),
                    shared_context=json.loads(r["shared_context_json"] or "{}"),
                    final_output=r["final_output"],
                    total_tokens=r["total_tokens"] or 0,
                    total_cost_usd=r["total_cost_usd"] or 0.0,
                    max_budget_usd=r["max_budget_usd"] or 2.0,
                    replan_count=r["replan_count"] or 0,
                    error=r["error"],
                    created_at=r["created_at"],
                    updated_at=r["updated_at"],
                    completed_at=r["completed_at"],
                )
                for r in rows
            ]

    async def get_tasks(self, workflow_id: str) -> List[WorkflowTask]:
        await self.initialize()
        async with self._get_conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM orchestration_tasks WHERE workflow_id = ?",
                (workflow_id,),
            )
            rows = await cursor.fetchall()
            return [
                WorkflowTask(
                    task_id=r["task_id"],
                    workflow_id=r["workflow_id"],
                    name=r["name"],
                    description=r["description"],
                    agent_role=AgentRole(r["agent_role"]),
                    agent_id=r["agent_id"],
                    dependencies=json.loads(r["dependencies_json"] or "[]"),
                    status=TaskStatus(r["status"]),
                    condition=r["condition"],
                    requires_approval=bool(r["requires_approval"]),
                    approval_reason=r["approval_reason"],
                    is_optional=bool(r["is_optional"]),
                    tools=json.loads(r["tools_json"] or "[]"),
                    input_data=json.loads(r["input_data_json"] or "{}"),
                    output_data=json.loads(r["output_data_json"]) if r["output_data_json"] else None,
                    selected_model=r["selected_model"],
                    selected_provider=r["selected_provider"],
                    routing_reason=r["routing_reason"],
                    tokens_used=r["tokens_used"] or 0,
                    estimated_cost=r["estimated_cost"] or 0.0,
                    retry_count=r["retry_count"] or 0,
                    max_retries=r["max_retries"] or 2,
                    timeout_s=r["timeout_s"] or 30.0,
                    error=r["error"],
                    started_at=r["started_at"],
                    completed_at=r["completed_at"],
                )
                for r in rows
            ]

    async def save_approval(self, approval: ApprovalRequest) -> None:
        await self.initialize()
        async with self._get_conn() as conn:
            await conn.execute(
                """
                INSERT INTO orchestration_approvals (
                    approval_id, workflow_id, task_id, user_id, reason,
                    action_summary, status, decided_by, decision_note,
                    created_at, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(approval_id) DO UPDATE SET
                    status=excluded.status,
                    decided_by=excluded.decided_by,
                    decision_note=excluded.decision_note,
                    decided_at=excluded.decided_at
                """,
                (
                    approval.approval_id,
                    approval.workflow_id,
                    approval.task_id,
                    approval.user_id,
                    approval.reason,
                    approval.action_summary,
                    approval.status.value,
                    approval.decided_by,
                    approval.decision_note,
                    approval.created_at,
                    approval.decided_at,
                ),
            )
            await conn.commit()

    async def get_pending_approvals(self, workflow_id: str) -> List[ApprovalRequest]:
        await self.initialize()
        async with self._get_conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM orchestration_approvals WHERE workflow_id = ? AND status = 'PENDING'",
                (workflow_id,),
            )
            rows = await cursor.fetchall()
            return [
                ApprovalRequest(
                    approval_id=r["approval_id"],
                    workflow_id=r["workflow_id"],
                    task_id=r["task_id"],
                    user_id=r["user_id"],
                    reason=r["reason"],
                    action_summary=r["action_summary"],
                    status=ApprovalStatus(r["status"]),
                    decided_by=r["decided_by"],
                    decision_note=r["decision_note"],
                    created_at=r["created_at"],
                    decided_at=r["decided_at"],
                )
                for r in rows
            ]

    async def record_log(self, entry: ExecutionLogEntry) -> None:
        await self.initialize()
        async with self._get_conn() as conn:
            await conn.execute(
                """
                INSERT INTO orchestration_execution_logs (
                    log_id, workflow_id, task_id, event_type, message,
                    agent_id, model_alias, provider, metadata_json, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry.log_id,
                    entry.workflow_id,
                    entry.task_id,
                    entry.event_type,
                    entry.message,
                    entry.agent_id,
                    entry.model_alias,
                    entry.provider,
                    json.dumps(entry.metadata),
                    entry.timestamp,
                ),
            )
            await conn.commit()

    async def get_logs(self, workflow_id: str) -> List[ExecutionLogEntry]:
        await self.initialize()
        async with self._get_conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM orchestration_execution_logs WHERE workflow_id = ? ORDER BY timestamp ASC",
                (workflow_id,),
            )
            rows = await cursor.fetchall()
            return [
                ExecutionLogEntry(
                    log_id=r["log_id"],
                    workflow_id=r["workflow_id"],
                    task_id=r["task_id"],
                    event_type=r["event_type"],
                    message=r["message"],
                    agent_id=r["agent_id"],
                    model_alias=r["model_alias"],
                    provider=r["provider"],
                    metadata=json.loads(r["metadata_json"] or "{}"),
                    timestamp=r["timestamp"],
                )
                for r in rows
            ]

    async def save_artifact(self, artifact: ArtifactRecord) -> None:
        await self.initialize()
        async with self._get_conn() as conn:
            await conn.execute(
                """
                INSERT INTO orchestration_artifacts (
                    artifact_id, workflow_id, task_id, name, content_type, content, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact.artifact_id,
                    artifact.workflow_id,
                    artifact.task_id,
                    artifact.name,
                    artifact.content_type,
                    artifact.content,
                    artifact.created_at,
                ),
            )
            await conn.commit()

    async def get_artifacts(self, workflow_id: str) -> List[ArtifactRecord]:
        await self.initialize()
        async with self._get_conn() as conn:
            cursor = await conn.execute(
                "SELECT * FROM orchestration_artifacts WHERE workflow_id = ? ORDER BY created_at ASC",
                (workflow_id,),
            )
            rows = await cursor.fetchall()
            return [
                ArtifactRecord(
                    artifact_id=r["artifact_id"],
                    workflow_id=r["workflow_id"],
                    task_id=r["task_id"],
                    name=r["name"],
                    content_type=r["content_type"],
                    content=r["content"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    async def save_custom_agent(self, agent: AgentDefinition) -> None:
        await self.initialize()
        async with self._get_conn() as conn:
            await conn.execute(
                """
                INSERT INTO orchestration_agents (
                    agent_id, owner_user_id, name, description, role,
                    capabilities_json, model_preferences_json, system_instructions,
                    available_tools_json, input_schema_json, output_schema_json,
                    execution_timeout_s, token_budget, cost_budget_usd, max_retries,
                    is_custom, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(agent_id) DO UPDATE SET
                    name=excluded.name,
                    description=excluded.description,
                    system_instructions=excluded.system_instructions,
                    available_tools_json=excluded.available_tools_json,
                    execution_timeout_s=excluded.execution_timeout_s,
                    token_budget=excluded.token_budget,
                    cost_budget_usd=excluded.cost_budget_usd,
                    max_retries=excluded.max_retries
                """,
                (
                    agent.agent_id,
                    agent.owner_user_id,
                    agent.name,
                    agent.description,
                    agent.role.value,
                    json.dumps(agent.capabilities),
                    json.dumps(agent.model_preferences),
                    agent.system_instructions,
                    json.dumps(agent.available_tools),
                    json.dumps(agent.input_schema),
                    json.dumps(agent.output_schema),
                    agent.execution_timeout_s,
                    agent.token_budget,
                    agent.cost_budget_usd,
                    agent.max_retries,
                    1 if agent.is_custom else 0,
                    agent.created_at,
                ),
            )
            await conn.commit()

    async def list_custom_agents(self, user_id: Optional[str] = None) -> List[AgentDefinition]:
        await self.initialize()
        async with self._get_conn() as conn:
            if user_id:
                cursor = await conn.execute(
                    "SELECT * FROM orchestration_agents WHERE owner_user_id IS NULL OR owner_user_id = ?",
                    (user_id,),
                )
            else:
                cursor = await conn.execute("SELECT * FROM orchestration_agents")
            rows = await cursor.fetchall()
            return [
                AgentDefinition(
                    agent_id=r["agent_id"],
                    owner_user_id=r["owner_user_id"],
                    name=r["name"],
                    description=r["description"] or "",
                    role=AgentRole(r["role"]),
                    capabilities=json.loads(r["capabilities_json"] or "[]"),
                    model_preferences=json.loads(r["model_preferences_json"] or "[]"),
                    system_instructions=r["system_instructions"] or "",
                    available_tools=json.loads(r["available_tools_json"] or "[]"),
                    input_schema=json.loads(r["input_schema_json"] or "{}"),
                    output_schema=json.loads(r["output_schema_json"] or "{}"),
                    execution_timeout_s=r["execution_timeout_s"] or 30.0,
                    token_budget=r["token_budget"] or 4096,
                    cost_budget_usd=r["cost_budget_usd"] or 0.50,
                    max_retries=r["max_retries"] or 2,
                    is_custom=bool(r["is_custom"]),
                    created_at=r["created_at"],
                )
                for r in rows
            ]


default_orchestration_repo = OrchestrationRepository()
