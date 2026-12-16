"""DAG-based Workflow Execution Engine with adaptive recovery, approvals, and observability."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from app.core.config import settings
from app.core.cost import default_cost_calculator
from app.core.logging import get_logger
from app.domain.circuit_breaker import default_circuit_registry
from app.domain.entities import ChatMessage, GenerationParameters, NormalizedCompletion
from app.domain.evaluator import ResponseQualityEvaluator
from app.domain.multilingual import build_multilingual_instruction
from app.domain.retry import calculate_backoff, is_retryable_error
from app.orchestration.agents import (
    OrchestrationAgentRegistry,
    RouterBridge,
    default_agent_registry,
    default_router_bridge,
)
from app.orchestration.models import (
    AgentDefinition,
    AgentMessage,
    AgentRole,
    ApprovalRequest,
    ApprovalStatus,
    ArtifactRecord,
    ExecutionLogEntry,
    TaskStatus,
    WorkflowRecord,
    WorkflowStatus,
    WorkflowTask,
    generate_orch_id,
)
from app.orchestration.persistence import OrchestrationRepository, default_orchestration_repo
from app.orchestration.planner import DynamicTaskDecomposer, WorkflowValidator
from app.providers.base import BaseProviderAdapter
from app.providers.resolver import DynamicProviderAdapter

logger = get_logger("orchestration.executor")


class WorkflowAuthorizationError(PermissionError):
    """Raised when a user attempts to access or mutate another user's workflow."""

    pass


class WorkflowNotFoundError(LookupError):
    """Raised when a workflow_id does not exist."""

    pass


class WorkflowExecutor:
    """Executes multi-agent DAG workflows with concurrency limits, adaptive recovery, and approvals."""

    MAX_CONCURRENT_TASKS = 4
    MAX_REPLAN_ITERATIONS = 2

    def __init__(
        self,
        repository: Optional[OrchestrationRepository] = None,
        agent_registry: Optional[OrchestrationAgentRegistry] = None,
        router_bridge: Optional[RouterBridge] = None,
        adapter: Optional[BaseProviderAdapter] = None,
        max_concurrent_tasks: int = MAX_CONCURRENT_TASKS,
    ) -> None:
        self.repo = repository or default_orchestration_repo
        self.agent_registry = agent_registry or default_agent_registry
        self.router_bridge = router_bridge or default_router_bridge
        self.adapter = adapter or DynamicProviderAdapter()
        self.max_concurrent_tasks = max(1, min(max_concurrent_tasks, 16))
        self._cancel_flags: Dict[str, bool] = {}

    async def _log(
        self,
        workflow_id: str,
        event_type: str,
        message: str,
        task_id: Optional[str] = None,
        agent_id: Optional[str] = None,
        model_alias: Optional[str] = None,
        provider: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        entry = ExecutionLogEntry(
            log_id=generate_orch_id("log"),
            workflow_id=workflow_id,
            task_id=task_id,
            event_type=event_type,
            message=message,
            agent_id=agent_id,
            model_alias=model_alias,
            provider=provider,
            metadata=metadata or {},
        )
        await self.repo.record_log(entry)

    async def create_and_execute(
        self,
        user_id: str,
        objective: str,
        user_preference: str = "balanced",
        max_budget_usd: float = 2.0,
        max_concurrency: int = 4,
        require_approval_for_sensitive: bool = True,
        custom_tasks: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> WorkflowRecord:
        """Plans, validates, persists, and executes a multi-agent workflow."""
        plan = DynamicTaskDecomposer.plan_from_objective(
            objective=objective,
            max_budget_usd=max_budget_usd,
            max_concurrency=max_concurrency,
            require_approval_for_sensitive=require_approval_for_sensitive,
            custom_tasks=custom_tasks,
            metadata=metadata,
        )

        wf = WorkflowRecord(
            workflow_id=plan.workflow_id,
            user_id=user_id,
            objective=plan.objective,
            status=WorkflowStatus.PENDING,
            complexity=plan.complexity,
            plan_json=plan.to_dict(),
            shared_context={
                "user_preference": user_preference,
                "approved_tasks": [],
                "messages": [],
                **({"language": metadata["language"]} if metadata and metadata.get("language") else {}),
            },
            max_budget_usd=max_budget_usd,
        )
        await self.repo.save_workflow(wf)
        await self.repo.save_tasks(plan.tasks)
        await self._log(
            wf.workflow_id,
            "WORKFLOW_PLANNED",
            f"Planned {len(plan.tasks)} tasks across {len(plan.parallel_groups)} execution waves.",
            metadata={"parallel_groups": plan.parallel_groups, "complexity": plan.complexity},
        )
        return await self.run_workflow(wf.workflow_id, user_id=user_id, is_admin=True)

    async def get_authorized_workflow(
        self, workflow_id: str, user_id: str, is_admin: bool = False
    ) -> WorkflowRecord:
        wf = await self.repo.get_workflow(workflow_id)
        if not wf:
            raise WorkflowNotFoundError(f"Workflow '{workflow_id}' not found.")
        if not is_admin and wf.user_id != user_id:
            raise WorkflowAuthorizationError("You are not authorized to access this workflow.")
        return wf

    def _evaluate_condition(self, task: WorkflowTask, task_map: Dict[str, WorkflowTask]) -> bool:
        """Safely evaluates declarative task conditions without eval()."""
        cond = (task.condition or "").strip()
        if not cond or cond.lower() == "always":
            return True
        if cond.lower().startswith("contains:"):
            needle = cond.split(":", 1)[1].strip().lower()
            dep_outputs = " ".join(
                str((task_map[d].output_data or {}).get("content", ""))
                for d in task.dependencies
                if d in task_map
            ).lower()
            return needle in dep_outputs
        if cond.lower().startswith("not_empty:"):
            target_id = cond.split(":", 1)[1].strip()
            t = task_map.get(target_id)
            return bool(t and t.output_data and str(t.output_data.get("content", "")).strip())
        return True

    def _validate_tool_permissions(self, task: WorkflowTask, agent: AgentDefinition) -> List[str]:
        """Filters task tools against the agent's explicit allowlist."""
        if not task.tools:
            return []
        allowed = set(agent.available_tools or [])
        if "*" in allowed:
            return list(task.tools)
        return [t for t in task.tools if t in allowed]

    async def _invoke_agent_model(
        self,
        agent: AgentDefinition,
        messages: List[ChatMessage],
        model_alias: str,
        timeout_s: float,
        user_id: str,
    ) -> NormalizedCompletion:
        params = GenerationParameters(temperature=0.2, max_output_tokens=min(agent.token_budget, 4096))
        try:
            return await self.adapter.generate(
                messages=messages,
                parameters=params,
                model_alias=model_alias,
                timeout_seconds=timeout_s,
                user_id=user_id,
            )
        except TypeError:
            return await self.adapter.generate(
                messages=messages,
                parameters=params,
                model_alias=model_alias,
                timeout_seconds=timeout_s,
            )

    async def _execute_single_task(
        self,
        wf: WorkflowRecord,
        task: WorkflowTask,
        task_map: Dict[str, WorkflowTask],
        semaphore: asyncio.Semaphore,
    ) -> None:
        async with semaphore:
            if self._cancel_flags.get(wf.workflow_id) or wf.status == WorkflowStatus.CANCELLED:
                task.status = TaskStatus.CANCELLED
                await self.repo.save_tasks([task])
                return

            agent = self.agent_registry.get_for_role(task.agent_role, preferred_agent_id=task.agent_id)
            task.agent_id = agent.agent_id

            # Budget check before starting
            budget_remaining = max(0.0, wf.max_budget_usd - wf.total_cost_usd)
            if budget_remaining <= 0.0:
                if task.is_optional:
                    task.status = TaskStatus.SKIPPED
                    task.error = "Skipped optional task: workflow budget exhausted."
                    await self.repo.save_tasks([task])
                    await self._log(wf.workflow_id, "TASK_SKIPPED", task.error, task_id=task.task_id)
                    return
                task.status = TaskStatus.FAILED
                task.error = f"Workflow budget limit (${wf.max_budget_usd:.4f}) reached."
                await self.repo.save_tasks([task])
                await self._log(wf.workflow_id, "BUDGET_EXCEEDED", task.error, task_id=task.task_id)
                return

            if task.is_optional and wf.max_budget_usd > 0 and (budget_remaining / wf.max_budget_usd) < 0.15:
                task.status = TaskStatus.SKIPPED
                task.error = "Skipped optional task: workflow budget below 15% threshold."
                await self.repo.save_tasks([task])
                await self._log(wf.workflow_id, "TASK_SKIPPED", task.error, task_id=task.task_id)
                return

            # Validate tool permissions
            permitted_tools = self._validate_tool_permissions(task, agent)
            if len(permitted_tools) < len(task.tools):
                denied = set(task.tools) - set(permitted_tools)
                await self._log(
                    wf.workflow_id,
                    "SECURITY_TOOL_DENIED",
                    f"Blocked unauthorized tools for {agent.name}: {sorted(denied)}",
                    task_id=task.task_id,
                    agent_id=agent.agent_id,
                )

            # Build structured upstream context from completed dependencies
            upstream_messages: List[Dict[str, Any]] = []
            for dep_id in task.dependencies:
                dep_task = task_map.get(dep_id)
                if dep_task and dep_task.output_data:
                    msg = AgentMessage(
                        sender_agent=dep_task.agent_id,
                        recipient_agent=agent.agent_id,
                        task_id=dep_id,
                        payload={
                            "task_name": dep_task.name,
                            "content": dep_task.output_data.get("content", ""),
                        },
                        artifact_refs=dep_task.output_data.get("artifact_refs", []),
                    )
                    upstream_messages.append(msg.to_dict())

            user_pref = str(wf.shared_context.get("user_preference", "balanced"))
            excluded_models: List[str] = []
            task.status = TaskStatus.RUNNING
            task.started_at = time.time()
            await self.repo.save_tasks([task])

            last_err: Optional[Exception] = None
            completion: Optional[NormalizedCompletion] = None
            selection = None

            for attempt in range(task.max_retries + 1):
                if self._cancel_flags.get(wf.workflow_id):
                    task.status = TaskStatus.CANCELLED
                    await self.repo.save_tasks([task])
                    return

                if attempt > 0:
                    task.status = TaskStatus.RETRYING
                    task.retry_count = attempt
                    await self.repo.save_tasks([task])

                selection = self.router_bridge.select_model_for_task(
                    task=task,
                    agent=agent,
                    user_id=wf.user_id,
                    user_preference=user_pref,
                    budget_remaining_usd=budget_remaining,
                    excluded_models=excluded_models,
                )
                task.selected_model = selection.model_alias
                task.selected_provider = selection.provider
                task.routing_reason = selection.reason

                await self._log(
                    wf.workflow_id,
                    "MODEL_SELECTED" if attempt == 0 else "TASK_RETRY_MODEL_SELECTED",
                    f"Selected {selection.model_alias} ({selection.provider}) for {task.name}: {selection.reason}",
                    task_id=task.task_id,
                    agent_id=agent.agent_id,
                    model_alias=selection.model_alias,
                    provider=selection.provider,
                )

                context_block = ""
                if upstream_messages:
                    context_block = "\n\nUpstream Agent Context:\n" + "\n".join(
                        f"- [{m['sender_agent']} / {m['task_id']}]: {m['payload'].get('content', '')[:2000]}"
                        for m in upstream_messages
                    )

                prompt_content = (
                    f"Workflow Objective: {wf.objective}\n"
                    f"Subtask: {task.name}\n"
                    f"Instructions: {task.description}"
                    f"{context_block}"
                )
                if task.input_data:
                    prompt_content += f"\nInput Data: {task.input_data}"

                system_text = agent.system_instructions or agent.description
                wf_lang = (wf.shared_context or {}).get("language")
                lang_instruction = build_multilingual_instruction(wf_lang, wf.objective)
                if lang_instruction:
                    system_text = f"{system_text}\n\n{lang_instruction}".strip()

                messages = [
                    ChatMessage(role="system", content=system_text),
                    ChatMessage(role="user", content=prompt_content),
                ]

                per_agent_timeout = min(
                    max(task.timeout_s, agent.execution_timeout_s),
                    settings.ORCHESTRATION_TIMEOUT_SECONDS,
                )
                try:
                    completion = await asyncio.wait_for(
                        self._invoke_agent_model(
                            agent=agent,
                            messages=messages,
                            model_alias=selection.model_alias,
                            timeout_s=per_agent_timeout,
                            user_id=wf.user_id,
                        ),
                        timeout=per_agent_timeout + 2.0,
                    )
                    default_circuit_registry.record_outcome(selection.model_alias, success=True)
                    break
                except Exception as exc:
                    last_err = exc
                    excluded_models.append(selection.model_alias)
                    default_circuit_registry.record_outcome(selection.model_alias, success=False, error=exc)
                    await self._log(
                        wf.workflow_id,
                        "TASK_ATTEMPT_FAILED",
                        f"Attempt {attempt + 1} failed on {selection.model_alias} ({selection.provider}): {type(exc).__name__}",
                        task_id=task.task_id,
                        agent_id=agent.agent_id,
                        model_alias=selection.model_alias,
                        provider=selection.provider,
                    )
                    is_transient = isinstance(exc, asyncio.TimeoutError) or is_retryable_error(exc)
                    if not is_transient and attempt >= task.max_retries:
                        break
                    if attempt < task.max_retries:
                        delay = calculate_backoff(attempt + 1, base_delay_s=0.1, max_delay_s=2.0, jitter=True)
                        await asyncio.sleep(delay)

            if not completion:
                task.status = TaskStatus.FAILED
                task.error = str(last_err or "Task execution failed")
                task.completed_at = time.time()
                await self.repo.save_tasks([task])
                await self._log(wf.workflow_id, "TASK_FAILED", task.error, task_id=task.task_id)
                return

            # Adaptive quality check (Scenario B): route to Reviewer Agent if quality is low and replan budget allows
            eval_res = ResponseQualityEvaluator.evaluate(
                prompt_messages=[ChatMessage(role="user", content=task.description)],
                response_text=completion.content or "",
                quality_threshold=0.60,
            )
            if (
                not eval_res.passed
                and task.agent_role != AgentRole.REVIEWER
                and wf.replan_count < self.MAX_REPLAN_ITERATIONS
            ):
                wf.replan_count += 1
                await self._log(
                    wf.workflow_id,
                    "ADAPTIVE_REVIEW_TRIGGERED",
                    f"Quality score ({eval_res.overall_score:.2f}) below threshold; requesting Reviewer critique.",
                    task_id=task.task_id,
                    agent_id="agent_reviewer",
                )
                reviewer = self.agent_registry.get_for_role(AgentRole.REVIEWER)
                rev_sel = self.router_bridge.select_model_for_task(
                    task=task,
                    agent=reviewer,
                    user_id=wf.user_id,
                    user_preference=user_pref,
                    budget_remaining_usd=budget_remaining,
                )
                try:
                    critique = await self._invoke_agent_model(
                        agent=reviewer,
                        messages=[
                            ChatMessage(role="system", content=reviewer.system_instructions),
                            ChatMessage(
                                role="user",
                                content=f"Review and improve this draft for '{task.name}':\n{completion.content}",
                            ),
                        ],
                        model_alias=rev_sel.model_alias,
                        timeout_s=reviewer.execution_timeout_s,
                        user_id=wf.user_id,
                    )
                    if critique and critique.content and len(critique.content.strip()) > len(completion.content.strip()):
                        completion = critique
                except Exception:
                    pass

            cost_res = default_cost_calculator.calculate(
                model_alias=completion.model_alias,
                input_tokens=completion.input_tokens,
                output_tokens=completion.output_tokens,
                is_provider_usage=completion.raw_usage_available,
            )
            task_cost = cost_res.estimated_cost or 0.0
            task.tokens_used = completion.total_tokens
            task.estimated_cost = task_cost
            task.selected_model = completion.model_alias
            task.selected_provider = completion.provider

            # Persist artifact
            artifact = ArtifactRecord(
                artifact_id=generate_orch_id("art"),
                workflow_id=wf.workflow_id,
                task_id=task.task_id,
                name=f"{task.task_id}_output.md",
                content_type="text/markdown",
                content=completion.content,
            )
            await self.repo.save_artifact(artifact)

            task.output_data = {
                "content": completion.content,
                "model": completion.model_alias,
                "provider": completion.provider,
                "tokens": completion.total_tokens,
                "cost_usd": task_cost,
                "artifact_refs": [artifact.artifact_id],
            }
            task.status = TaskStatus.COMPLETED
            task.completed_at = time.time()
            await self.repo.save_tasks([task])

            wf.total_tokens += completion.total_tokens
            wf.total_cost_usd += task_cost
            wf.shared_context.setdefault("messages", []).append(
                AgentMessage(
                    sender_agent=agent.agent_id,
                    recipient_agent="orchestrator",
                    task_id=task.task_id,
                    payload={"content": completion.content[:1000]},
                    artifact_refs=[artifact.artifact_id],
                ).to_dict()
            )
            await self.repo.save_workflow(wf)
            await self._log(
                wf.workflow_id,
                "TASK_COMPLETED",
                f"Task '{task.name}' completed via {completion.model_alias}.",
                task_id=task.task_id,
                agent_id=agent.agent_id,
                model_alias=completion.model_alias,
                provider=completion.provider,
                metadata={"tokens": completion.total_tokens, "cost_usd": task_cost},
            )

    async def run_workflow(
        self,
        workflow_id: str,
        user_id: str,
        is_admin: bool = False,
    ) -> WorkflowRecord:
        """Executes or resumes a persisted DAG workflow respecting dependencies, concurrency, and approvals."""
        wf = await self.get_authorized_workflow(workflow_id, user_id, is_admin=is_admin)
        if wf.status in (WorkflowStatus.COMPLETED, WorkflowStatus.CANCELLED):
            return wf

        tasks = await self.repo.get_tasks(workflow_id)
        WorkflowValidator.validate(tasks)
        task_map: Dict[str, WorkflowTask] = {t.task_id: t for t in tasks}

        wf.status = WorkflowStatus.RUNNING
        wf.error = None
        await self.repo.save_workflow(wf)

        max_conc = int((wf.plan_json or {}).get("max_concurrency", self.max_concurrent_tasks))
        semaphore = asyncio.Semaphore(max(1, min(max_conc, 16)))
        approved_tasks = set(wf.shared_context.get("approved_tasks", []))

        while True:
            if self._cancel_flags.get(workflow_id):
                wf.status = WorkflowStatus.CANCELLED
                wf.completed_at = time.time()
                for t in tasks:
                    if t.status in (TaskStatus.PENDING, TaskStatus.READY, TaskStatus.RUNNING):
                        t.status = TaskStatus.CANCELLED
                await self.repo.save_tasks(tasks)
                await self.repo.save_workflow(wf)
                await self._log(workflow_id, "WORKFLOW_CANCELLED", "Workflow cancelled by user.")
                return wf

            # Mark tasks whose required dependency failed/cancelled as SKIPPED
            changed = False
            for t in tasks:
                if t.status == TaskStatus.PENDING:
                    dep_states = [task_map[d].status for d in t.dependencies if d in task_map]
                    if any(s in (TaskStatus.FAILED, TaskStatus.CANCELLED) for s in dep_states):
                        t.status = TaskStatus.SKIPPED
                        t.error = "Skipped because upstream dependency failed or was cancelled."
                        changed = True
                    elif all(s in (TaskStatus.COMPLETED, TaskStatus.SKIPPED) for s in dep_states):
                        if not self._evaluate_condition(t, task_map):
                            t.status = TaskStatus.SKIPPED
                            t.error = f"Condition '{t.condition}' evaluated to false."
                            changed = True
                        else:
                            t.status = TaskStatus.READY
                            changed = True
            if changed:
                await self.repo.save_tasks(tasks)

            ready_tasks = [t for t in tasks if t.status == TaskStatus.READY]
            if not ready_tasks:
                break

            # Check for Human-in-the-Loop Approval Gate
            approval_needed = [t for t in ready_tasks if t.requires_approval and t.task_id not in approved_tasks]
            if approval_needed:
                target = approval_needed[0]
                existing_pending = await self.repo.get_pending_approvals(workflow_id)
                if not any(a.task_id == target.task_id for a in existing_pending):
                    approval = ApprovalRequest(
                        approval_id=generate_orch_id("appr"),
                        workflow_id=workflow_id,
                        task_id=target.task_id,
                        user_id=wf.user_id,
                        reason=target.approval_reason or "Sensitive task requires human authorization.",
                        action_summary=f"{target.name}: {target.description[:200]}",
                    )
                    await self.repo.save_approval(approval)
                wf.status = WorkflowStatus.AWAITING_APPROVAL
                await self.repo.save_workflow(wf)
                await self._log(
                    workflow_id,
                    "APPROVAL_REQUIRED",
                    f"Workflow paused awaiting approval for task '{target.name}'.",
                    task_id=target.task_id,
                )
                return wf

            # Execute all READY tasks concurrently within semaphore limit
            await asyncio.gather(*(self._execute_single_task(wf, t, task_map, semaphore) for t in ready_tasks))

        # Finalize workflow status
        failed_required = [t for t in tasks if t.status == TaskStatus.FAILED and not t.is_optional]
        completed_tasks = [t for t in tasks if t.status == TaskStatus.COMPLETED]
        if failed_required:
            wf.status = WorkflowStatus.FAILED
            wf.error = "; ".join(f"{t.task_id}: {t.error}" for t in failed_required)
        else:
            wf.status = WorkflowStatus.COMPLETED
            if completed_tasks:
                last_out = completed_tasks[-1].output_data or {}
                wf.final_output = str(last_out.get("content", ""))

        wf.completed_at = time.time()
        await self.repo.save_workflow(wf)
        await self._log(
            workflow_id,
            f"WORKFLOW_{wf.status.value}",
            f"Workflow finished with status {wf.status.value}.",
            metadata={"total_tokens": wf.total_tokens, "total_cost_usd": wf.total_cost_usd},
        )
        return wf

    async def approve_workflow(
        self, workflow_id: str, user_id: str, is_admin: bool = False, note: Optional[str] = None
    ) -> WorkflowRecord:
        wf = await self.get_authorized_workflow(workflow_id, user_id, is_admin=is_admin)
        pending = await self.repo.get_pending_approvals(workflow_id)
        approved_list = list(wf.shared_context.get("approved_tasks", []))
        for appr in pending:
            appr.status = ApprovalStatus.APPROVED
            appr.decided_by = user_id
            appr.decision_note = note or "Approved"
            appr.decided_at = time.time()
            await self.repo.save_approval(appr)
            if appr.task_id not in approved_list:
                approved_list.append(appr.task_id)
        wf.shared_context["approved_tasks"] = approved_list
        await self.repo.save_workflow(wf)
        await self._log(workflow_id, "APPROVAL_GRANTED", f"Approved by {user_id}.")
        return await self.run_workflow(workflow_id, user_id=user_id, is_admin=is_admin)

    async def reject_workflow(
        self, workflow_id: str, user_id: str, is_admin: bool = False, note: Optional[str] = None
    ) -> WorkflowRecord:
        wf = await self.get_authorized_workflow(workflow_id, user_id, is_admin=is_admin)
        pending = await self.repo.get_pending_approvals(workflow_id)
        tasks = await self.repo.get_tasks(workflow_id)
        for appr in pending:
            appr.status = ApprovalStatus.REJECTED
            appr.decided_by = user_id
            appr.decision_note = note or "Rejected"
            appr.decided_at = time.time()
            await self.repo.save_approval(appr)
        for t in tasks:
            if t.status in (TaskStatus.PENDING, TaskStatus.READY):
                t.status = TaskStatus.CANCELLED
        await self.repo.save_tasks(tasks)
        wf.status = WorkflowStatus.CANCELLED
        wf.error = f"Rejected by {user_id}: {note or 'No reason provided'}"
        wf.completed_at = time.time()
        await self.repo.save_workflow(wf)
        await self._log(workflow_id, "APPROVAL_REJECTED", wf.error)
        return wf

    async def cancel_workflow(self, workflow_id: str, user_id: str, is_admin: bool = False) -> WorkflowRecord:
        wf = await self.get_authorized_workflow(workflow_id, user_id, is_admin=is_admin)
        self._cancel_flags[workflow_id] = True
        tasks = await self.repo.get_tasks(workflow_id)
        for t in tasks:
            if t.status in (TaskStatus.PENDING, TaskStatus.READY, TaskStatus.RUNNING):
                t.status = TaskStatus.CANCELLED
        await self.repo.save_tasks(tasks)
        wf.status = WorkflowStatus.CANCELLED
        wf.completed_at = time.time()
        await self.repo.save_workflow(wf)
        await self._log(workflow_id, "WORKFLOW_CANCELLED", f"Cancelled by {user_id}.")
        return wf

    async def retry_workflow(self, workflow_id: str, user_id: str, is_admin: bool = False) -> WorkflowRecord:
        wf = await self.get_authorized_workflow(workflow_id, user_id, is_admin=is_admin)
        self._cancel_flags.pop(workflow_id, None)
        tasks = await self.repo.get_tasks(workflow_id)
        for t in tasks:
            if t.status in (TaskStatus.FAILED, TaskStatus.SKIPPED, TaskStatus.CANCELLED):
                t.status = TaskStatus.PENDING
                t.error = None
                t.retry_count = 0
        await self.repo.save_tasks(tasks)
        wf.status = WorkflowStatus.PENDING
        wf.error = None
        wf.completed_at = None
        await self.repo.save_workflow(wf)
        await self._log(workflow_id, "WORKFLOW_RETRY", f"Retry triggered by {user_id}.")
        return await self.run_workflow(workflow_id, user_id=user_id, is_admin=is_admin)

    async def resume_workflow(self, workflow_id: str, user_id: str, is_admin: bool = False) -> WorkflowRecord:
        self._cancel_flags.pop(workflow_id, None)
        return await self.run_workflow(workflow_id, user_id=user_id, is_admin=is_admin)

    async def get_trace(self, workflow_id: str, user_id: str, is_admin: bool = False) -> Dict[str, Any]:
        wf = await self.get_authorized_workflow(workflow_id, user_id, is_admin=is_admin)
        tasks = await self.repo.get_tasks(workflow_id)
        logs = await self.repo.get_logs(workflow_id)
        artifacts = await self.repo.get_artifacts(workflow_id)
        approvals = await self.repo.get_pending_approvals(workflow_id)
        return {
            "workflow": wf.to_dict(),
            "tasks": [t.to_dict() for t in tasks],
            "timeline": [log.to_dict() for log in logs],
            "artifacts": [a.to_dict() for a in artifacts],
            "pending_approvals": [a.to_dict() for a in approvals],
        }


default_workflow_executor = WorkflowExecutor()
