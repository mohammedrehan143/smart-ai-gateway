"""Dynamic task decomposition and DAG workflow validation."""

from __future__ import annotations

import re
from collections import defaultdict, deque
from typing import Any, Dict, List, Optional

from app.domain.entities import ChatMessage
from app.domain.intent_engine import default_intent_engine
from app.orchestration.models import (
    AgentRole,
    TaskStatus,
    WorkflowDefinition,
    WorkflowTask,
    generate_orch_id,
)


class WorkflowValidationError(ValueError):
    """Raised when a workflow DAG fails structural or safety validation."""

    pass


class WorkflowValidator:
    """Validates workflow DAGs for acyclicity, valid dependencies, and depth/size limits."""

    MAX_WORKFLOW_DEPTH = 12
    MAX_WORKFLOW_TASKS = 30

    @classmethod
    def validate(
        cls,
        tasks: List[WorkflowTask],
        max_depth: int = MAX_WORKFLOW_DEPTH,
        max_tasks: int = MAX_WORKFLOW_TASKS,
    ) -> List[List[str]]:
        """Validates DAG structure and returns topological parallel execution waves.

        Raises:
            WorkflowValidationError: On empty graph, duplicate IDs, missing dependencies,
                circular dependencies, or depth/size limit violations.
        """
        if not tasks:
            raise WorkflowValidationError("Workflow must contain at least one task.")
        if len(tasks) > max_tasks:
            raise WorkflowValidationError(f"Workflow exceeds maximum task limit ({len(tasks)} > {max_tasks}).")

        task_map: Dict[str, WorkflowTask] = {}
        for task in tasks:
            if not task.task_id or not task.task_id.strip():
                raise WorkflowValidationError("Every task must have a non-empty task_id.")
            if task.task_id in task_map:
                raise WorkflowValidationError(f"Duplicate task_id detected: '{task.task_id}'.")
            task_map[task.task_id] = task

        in_degree: Dict[str, int] = {tid: 0 for tid in task_map}
        dependents: Dict[str, List[str]] = defaultdict(list)

        for task in tasks:
            seen_deps = set()
            for dep_id in task.dependencies:
                if dep_id == task.task_id:
                    raise WorkflowValidationError(f"Task '{task.task_id}' cannot depend on itself.")
                if dep_id not in task_map:
                    raise WorkflowValidationError(
                        f"Task '{task.task_id}' depends on unknown task '{dep_id}'."
                    )
                if dep_id not in seen_deps:
                    seen_deps.add(dep_id)
                    dependents[dep_id].append(task.task_id)
                    in_degree[task.task_id] += 1

        # Kahn's algorithm grouped by topological wave (parallel execution layers)
        queue = deque([tid for tid, deg in in_degree.items() if deg == 0])
        waves: List[List[str]] = []
        visited_count = 0

        while queue:
            wave_size = len(queue)
            current_wave: List[str] = []
            for _ in range(wave_size):
                tid = queue.popleft()
                current_wave.append(tid)
                visited_count += 1
                for nxt in dependents[tid]:
                    in_degree[nxt] -= 1
                    if in_degree[nxt] == 0:
                        queue.append(nxt)
            waves.append(current_wave)

        if visited_count != len(tasks):
            raise WorkflowValidationError("Circular dependency detected in workflow DAG.")

        if len(waves) > max_depth:
            raise WorkflowValidationError(
                f"Workflow depth ({len(waves)}) exceeds maximum allowed depth ({max_depth})."
            )

        return waves


class DynamicTaskDecomposer:
    """Decomposes complex user objectives into validated multi-agent DAG workflows."""

    _SENSITIVE_PATTERNS = re.compile(
        r"\b(execute code|run command|shell|delete file|modify file|write file|database|drop table|deploy|external api)\b",
        re.IGNORECASE,
    )

    @classmethod
    def _detect_approval_requirement(cls, text: str) -> Optional[str]:
        match = cls._SENSITIVE_PATTERNS.search(text)
        if match:
            return f"Sensitive action detected ('{match.group(0)}'); requires human approval."
        return None

    @classmethod
    def plan_from_objective(
        cls,
        objective: str,
        workflow_id: Optional[str] = None,
        max_budget_usd: float = 2.0,
        max_concurrency: int = 4,
        require_approval_for_sensitive: bool = True,
        custom_tasks: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> WorkflowDefinition:
        """Creates and validates a structured WorkflowDefinition from an objective or explicit task specs."""
        wf_id = workflow_id or generate_orch_id("wf")
        clean_obj = (objective or "").strip()
        if not clean_obj:
            raise WorkflowValidationError("Workflow objective cannot be empty.")

        profile = default_intent_engine.analyze([ChatMessage(role="user", content=clean_obj)])
        complexity = profile.complexity.value

        if custom_tasks:
            tasks = cls._build_from_custom_specs(wf_id, custom_tasks, require_approval_for_sensitive)
            rationale = "Validated user-defined workflow DAG."
        else:
            tasks, rationale = cls._decompose_objective(
                wf_id=wf_id,
                objective=clean_obj,
                category=profile.category.value,
                complexity=complexity,
                require_approval_for_sensitive=require_approval_for_sensitive,
            )

        waves = WorkflowValidator.validate(tasks)

        # Rough pre-execution estimate (actual routing & cost are computed per-task via RouterBridge)
        est_cost = round(0.002 * len(tasks), 6)

        return WorkflowDefinition(
            workflow_id=wf_id,
            objective=clean_obj,
            tasks=tasks,
            complexity=complexity,
            rationale=rationale,
            parallel_groups=waves,
            estimated_cost_usd=est_cost,
            max_budget_usd=max_budget_usd,
            max_concurrency=max_concurrency,
            metadata=metadata or {},
        )

    @classmethod
    def _build_from_custom_specs(
        cls,
        wf_id: str,
        specs: List[Dict[str, Any]],
        require_approval_for_sensitive: bool,
    ) -> List[WorkflowTask]:
        tasks: List[WorkflowTask] = []
        for idx, raw in enumerate(specs):
            tid = str(raw.get("task_id") or f"task_{idx + 1}").strip()
            role_raw = str(raw.get("agent_role") or "analysis").strip().lower()
            try:
                role = AgentRole(role_raw)
            except ValueError:
                role = AgentRole.CUSTOM

            desc = str(raw.get("description") or raw.get("name") or "").strip()
            approval_reason = raw.get("approval_reason")
            req_approval = bool(raw.get("requires_approval", False))
            if require_approval_for_sensitive and not req_approval:
                detected = cls._detect_approval_requirement(desc)
                if detected:
                    req_approval = True
                    approval_reason = detected

            tasks.append(
                WorkflowTask(
                    task_id=tid,
                    workflow_id=wf_id,
                    name=str(raw.get("name") or tid),
                    description=desc or f"Execute {tid}",
                    agent_role=role,
                    agent_id=str(raw.get("agent_id") or f"agent_{role.value}"),
                    dependencies=[str(d) for d in raw.get("dependencies", [])],
                    status=TaskStatus.PENDING,
                    condition=raw.get("condition"),
                    requires_approval=req_approval,
                    approval_reason=approval_reason,
                    is_optional=bool(raw.get("is_optional", False)),
                    tools=[str(t) for t in raw.get("tools", [])],
                    input_data=dict(raw.get("input_data") or {}),
                    max_retries=int(raw.get("max_retries", 2)),
                    timeout_s=float(raw.get("timeout_s", 30.0)),
                )
            )
        return tasks

    @classmethod
    def _decompose_objective(
        cls,
        wf_id: str,
        objective: str,
        category: str,
        complexity: str,
        require_approval_for_sensitive: bool,
    ) -> tuple[List[WorkflowTask], str]:
        lower = objective.lower()
        sensitive_reason = cls._detect_approval_requirement(objective) if require_approval_for_sensitive else None

        # Pattern 1: Research / Competitor / Market / Report workflows (parallel research + data gathering)
        if any(kw in lower for kw in ("competitor", "research", "market", "benchmark", "survey", "compare")):
            tasks = [
                WorkflowTask(
                    task_id="task_1",
                    workflow_id=wf_id,
                    name="Research Landscape & Entities",
                    description=f"Research key entities, background, and primary sources for: {objective}",
                    agent_role=AgentRole.RESEARCH,
                    agent_id="agent_research",
                    dependencies=[],
                ),
                WorkflowTask(
                    task_id="task_2",
                    workflow_id=wf_id,
                    name="Collect Product & Technical Details",
                    description=f"Gather detailed specifications, features, and metrics relevant to: {objective}",
                    agent_role=AgentRole.RESEARCH,
                    agent_id="agent_research",
                    dependencies=[],
                ),
                WorkflowTask(
                    task_id="task_3",
                    workflow_id=wf_id,
                    name="Analyze Findings & Positioning",
                    description="Synthesize parallel research outputs, compare trade-offs, and identify key insights.",
                    agent_role=AgentRole.ANALYSIS,
                    agent_id="agent_analysis",
                    dependencies=["task_1", "task_2"],
                ),
                WorkflowTask(
                    task_id="task_4",
                    workflow_id=wf_id,
                    name="Draft Structured Report",
                    description="Produce a clear, structured executive report from the analyzed findings.",
                    agent_role=AgentRole.WRITER,
                    agent_id="agent_writer",
                    dependencies=["task_3"],
                ),
                WorkflowTask(
                    task_id="task_5",
                    workflow_id=wf_id,
                    name="Review & Verify Report",
                    description="Critically review the report for accuracy, completeness, and clarity.",
                    agent_role=AgentRole.REVIEWER,
                    agent_id="agent_reviewer",
                    dependencies=["task_4"],
                    is_optional=False,
                ),
            ]
            return tasks, "Decomposed into parallel research tasks feeding into analysis, report generation, and review."

        # Pattern 2: Coding / Engineering / Architecture / Debugging workflows
        if category in ("coding", "debugging", "architecture") or any(
            kw in lower for kw in ("code", "implement", "build", "api", "refactor", "debug", "fix", "architecture")
        ):
            tasks = [
                WorkflowTask(
                    task_id="task_1",
                    workflow_id=wf_id,
                    name="Architecture & Implementation Plan",
                    description=f"Analyze requirements, edge cases, and design a concrete plan for: {objective}",
                    agent_role=AgentRole.PLANNER,
                    agent_id="agent_planner",
                    dependencies=[],
                ),
                WorkflowTask(
                    task_id="task_2",
                    workflow_id=wf_id,
                    name="Implement Solution",
                    description=f"Produce clean, production-grade implementation for: {objective}",
                    agent_role=AgentRole.CODING,
                    agent_id="agent_coding",
                    dependencies=["task_1"],
                    requires_approval=bool(sensitive_reason),
                    approval_reason=sensitive_reason,
                ),
                WorkflowTask(
                    task_id="task_3",
                    workflow_id=wf_id,
                    name="Security & Edge-Case Analysis",
                    description="Evaluate potential failure modes, security risks, and test scenarios.",
                    agent_role=AgentRole.ANALYSIS,
                    agent_id="agent_analysis",
                    dependencies=["task_1"],
                ),
                WorkflowTask(
                    task_id="task_4",
                    workflow_id=wf_id,
                    name="Code & Quality Review",
                    description="Review implementation against requirements and edge-case analysis.",
                    agent_role=AgentRole.REVIEWER,
                    agent_id="agent_reviewer",
                    dependencies=["task_2", "task_3"],
                ),
                WorkflowTask(
                    task_id="task_5",
                    workflow_id=wf_id,
                    name="Final Summary & Usage Notes",
                    description="Summarize the solution, key changes, and verification steps.",
                    agent_role=AgentRole.SUMMARIZER,
                    agent_id="agent_summarizer",
                    dependencies=["task_4"],
                    is_optional=True,
                ),
            ]
            return tasks, "Decomposed into planning, parallel implementation/risk-analysis, review, and summary."

        # Pattern 3: Data Analysis / General Complex Multi-Step Workflow
        tasks = [
            WorkflowTask(
                task_id="task_1",
                workflow_id=wf_id,
                name="Decompose & Scope Objective",
                description=f"Identify core questions, constraints, and success criteria for: {objective}",
                agent_role=AgentRole.PLANNER,
                agent_id="agent_planner",
                dependencies=[],
            ),
            WorkflowTask(
                task_id="task_2",
                workflow_id=wf_id,
                name="Deep Analysis",
                description=f"Perform thorough analytical evaluation for: {objective}",
                agent_role=AgentRole.ANALYSIS,
                agent_id="agent_analysis",
                dependencies=["task_1"],
                requires_approval=bool(sensitive_reason),
                approval_reason=sensitive_reason,
            ),
            WorkflowTask(
                task_id="task_3",
                workflow_id=wf_id,
                name="Synthesize Deliverable",
                description="Draft the final structured output incorporating analytical insights.",
                agent_role=AgentRole.WRITER,
                agent_id="agent_writer",
                dependencies=["task_2"],
            ),
            WorkflowTask(
                task_id="task_4",
                workflow_id=wf_id,
                name="Quality Review & Summary",
                description="Verify completeness and produce a concise executive summary.",
                agent_role=AgentRole.REVIEWER,
                agent_id="agent_reviewer",
                dependencies=["task_3"],
            ),
        ]
        return tasks, "Decomposed into structured planning, analysis, synthesis, and review stages."
