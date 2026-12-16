"""Multi-agent registry and integration bridge to the existing Smart AI Gateway router."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

from app.core.config import settings
from app.domain.circuit_breaker import default_circuit_registry
from app.domain.entities import ChatMessage, RoutingDecision, RoutingOptions
from app.domain.modes import GatewayMode, normalize_gateway_mode
from app.domain.router import DeterministicRouter, default_router
from app.orchestration.models import AgentDefinition, AgentRole, WorkflowTask


@dataclass
class TaskModelSelection:
    """Result of routing an orchestration subtask through the existing DeterministicRouter."""

    model_alias: str
    provider: str
    tier: str
    reason: str
    estimated_cost: float
    routing_decision: RoutingDecision


class OrchestrationAgentRegistry:
    """Registry for built-in and custom developer-defined orchestration agents."""

    def __init__(self) -> None:
        self._agents: Dict[str, AgentDefinition] = {}
        self._register_builtin_agents()

    def _register_builtin_agents(self) -> None:
        builtins = [
            AgentDefinition(
                agent_id="agent_planner",
                name="Planner Agent",
                description="Decomposes complex objectives, defines dependencies, and establishes execution criteria.",
                role=AgentRole.PLANNER,
                capabilities=["architecture", "deep_reasoning", "chat"],
                model_preferences=["quality_first"],
                system_instructions=(
                    "You are the Planner Agent. Break down objectives clearly, identify constraints, "
                    "risks, and measurable success criteria."
                ),
                available_tools=["calculator", "lookup"],
                execution_timeout_s=45.0,
                token_budget=4096,
                cost_budget_usd=0.25,
                max_retries=2,
            ),
            AgentDefinition(
                agent_id="agent_research",
                name="Research Agent",
                description="Gathers structured domain knowledge, entity comparisons, and factual context.",
                role=AgentRole.RESEARCH,
                capabilities=["general_knowledge", "qa", "summarization"],
                model_preferences=["balanced"],
                system_instructions=(
                    "You are the Research Agent. Gather accurate, well-organized facts, trade-offs, "
                    "and structured observations."
                ),
                available_tools=["lookup"],
                execution_timeout_s=45.0,
                token_budget=4096,
                cost_budget_usd=0.20,
                max_retries=2,
            ),
            AgentDefinition(
                agent_id="agent_coding",
                name="Coding Agent",
                description="Designs, implements, and debugs production-quality software and scripts.",
                role=AgentRole.CODING,
                capabilities=["code_complex", "debugging", "code_simple"],
                model_preferences=["quality_first"],
                system_instructions=(
                    "You are the Coding Agent. Write clean, type-safe, well-structured code with "
                    "explicit edge-case handling."
                ),
                available_tools=["calculator"],
                execution_timeout_s=60.0,
                token_budget=8192,
                cost_budget_usd=0.40,
                max_retries=2,
            ),
            AgentDefinition(
                agent_id="agent_analysis",
                name="Analysis Agent",
                description="Performs quantitative, architectural, and comparative trade-off analysis.",
                role=AgentRole.ANALYSIS,
                capabilities=["deep_reasoning", "code_complex", "structured_writing"],
                model_preferences=["quality_first"],
                system_instructions=(
                    "You are the Analysis Agent. Synthesize upstream findings into rigorous, "
                    "evidence-backed conclusions."
                ),
                available_tools=["calculator", "lookup"],
                execution_timeout_s=45.0,
                token_budget=4096,
                cost_budget_usd=0.25,
                max_retries=2,
            ),
            AgentDefinition(
                agent_id="agent_writer",
                name="Writer Agent",
                description="Produces clear, structured reports, documentation, and deliverables.",
                role=AgentRole.WRITER,
                capabilities=["structured_writing", "summarization", "chat"],
                model_preferences=["balanced"],
                system_instructions=(
                    "You are the Writer Agent. Transform technical and analytical findings into "
                    "clear, well-structured prose."
                ),
                available_tools=[],
                execution_timeout_s=45.0,
                token_budget=4096,
                cost_budget_usd=0.20,
                max_retries=2,
            ),
            AgentDefinition(
                agent_id="agent_reviewer",
                name="Reviewer Agent",
                description="Independently verifies outputs for accuracy, completeness, and quality.",
                role=AgentRole.REVIEWER,
                capabilities=["deep_reasoning", "security_analysis", "debugging"],
                model_preferences=["quality_first"],
                system_instructions=(
                    "You are the Reviewer Agent. Critically verify correctness, completeness, and "
                    "clarity. Start with 'APPROVED:' if satisfactory or 'NEEDS_REVISION:' with specific fixes."
                ),
                available_tools=[],
                execution_timeout_s=45.0,
                token_budget=4096,
                cost_budget_usd=0.25,
                max_retries=2,
            ),
            AgentDefinition(
                agent_id="agent_summarizer",
                name="Summarizer Agent",
                description="Produces concise, economical executive summaries from upstream results.",
                role=AgentRole.SUMMARIZER,
                capabilities=["summarization", "chat"],
                model_preferences=["cost_optimized"],
                system_instructions=(
                    "You are the Summarizer Agent. Condense key outcomes, decisions, and next steps concisely."
                ),
                available_tools=[],
                execution_timeout_s=30.0,
                token_budget=2048,
                cost_budget_usd=0.05,
                max_retries=2,
            ),
        ]
        for ag in builtins:
            self._agents[ag.agent_id] = ag

    def register_agent(self, agent: AgentDefinition) -> AgentDefinition:
        self._agents[agent.agent_id] = agent
        return agent

    def get_agent(self, agent_id: str) -> Optional[AgentDefinition]:
        return self._agents.get(agent_id)

    def get_for_role(self, role: AgentRole, preferred_agent_id: Optional[str] = None) -> AgentDefinition:
        if preferred_agent_id and preferred_agent_id in self._agents:
            return self._agents[preferred_agent_id]
        role_id = f"agent_{role.value}"
        if role_id in self._agents:
            return self._agents[role_id]
        for ag in self._agents.values():
            if ag.role == role:
                return ag
        return self._agents["agent_analysis"]

    def list_agents(self, user_id: Optional[str] = None) -> List[AgentDefinition]:
        return [
            ag
            for ag in self._agents.values()
            if not ag.is_custom or ag.owner_user_id is None or ag.owner_user_id == user_id
        ]


class RouterBridge:
    """Delegates orchestration subtask model selection to the existing DeterministicRouter."""

    def __init__(self, router: Optional[DeterministicRouter] = None) -> None:
        self.router = router or default_router

    def select_model_for_task(
        self,
        task: WorkflowTask,
        agent: AgentDefinition,
        user_id: str,
        user_preference: str = "balanced",
        budget_remaining_usd: Optional[float] = None,
        excluded_models: Optional[List[str]] = None,
    ) -> TaskModelSelection:
        """Selects an appropriate model using the existing gateway DeterministicRouter."""
        # Role-aware strategy mapping while respecting budget pressure and intelligence mode
        raw_pref = (user_preference or "balanced").strip().lower()
        norm_mode = normalize_gateway_mode(raw_pref)
        is_known_mode = raw_pref in (
            "auto",
            "fast",
            "balanced",
            "strong",
            "expert",
            "weak",
            "cheap",
            "always_strong",
            "always_cheap",
        )
        strategy = user_preference or "balanced"
        quality_threshold: Optional[float] = None
        routed_mode: Optional[str] = None

        if budget_remaining_usd is not None and budget_remaining_usd < 0.05:
            strategy = "cost_optimized"
        elif is_known_mode and norm_mode in (GatewayMode.STRONG, GatewayMode.EXPERT):
            strategy = "quality_first"
            routed_mode = norm_mode.value
            if agent.role in (AgentRole.PLANNER, AgentRole.CODING, AgentRole.REVIEWER, AgentRole.ANALYSIS):
                quality_threshold = 0.85
        elif agent.role in (AgentRole.SUMMARIZER,):
            strategy = "cost_optimized"
            if is_known_mode and norm_mode == GatewayMode.FAST:
                routed_mode = GatewayMode.FAST.value
        elif agent.role in (AgentRole.PLANNER, AgentRole.CODING, AgentRole.REVIEWER, AgentRole.ANALYSIS):
            if strategy == "balanced":
                strategy = "quality_first"
            quality_threshold = 0.85
            if is_known_mode and norm_mode in (GatewayMode.AUTO, GatewayMode.BALANCED):
                routed_mode = norm_mode.value
        elif is_known_mode:
            routed_mode = norm_mode.value

        prompt_text = f"[{agent.name}] {task.name}: {task.description}"
        opts = RoutingOptions(
            policy="adaptive",
            mode=routed_mode,
            preference=strategy,
            strategy=strategy,
            quality_threshold=quality_threshold,
            user_id=user_id,
            max_cost_limit=min(agent.cost_budget_usd, budget_remaining_usd)
            if budget_remaining_usd is not None
            else agent.cost_budget_usd,
        )

        decision = self.router.route(
            messages=[
                ChatMessage(role="system", content=agent.system_instructions or agent.description),
                ChatMessage(role="user", content=prompt_text),
            ],
            options=opts,
            cheap_alias=settings.CHEAP_MODEL_ALIAS,
            strong_alias=settings.STRONG_MODEL_ALIAS,
            has_tools=bool(task.tools),
        )

        selected = decision.selected_model_alias
        provider = decision.selected_provider
        tier = decision.tier
        reason = decision.reason_message

        # Runtime failover: if selected model is in excluded_models, pick next healthy candidate
        excluded = set(excluded_models or [])
        if selected in excluded:
            candidates = list(decision.candidate_progression or []) + list(decision.alternative_eligible_models or [])
            for cand in candidates:
                if cand not in excluded and default_circuit_registry.is_model_healthy(cand):
                    meta = self.router.registry.get_model(cand)
                    selected = cand
                    provider = meta.provider if meta else provider
                    tier = meta.tier if meta else tier
                    reason = f"Adaptive fallback from '{decision.selected_model_alias}' to healthy candidate '{cand}'"
                    break

        return TaskModelSelection(
            model_alias=selected,
            provider=provider,
            tier=tier,
            reason=reason,
            estimated_cost=decision.estimated_cost or 0.0,
            routing_decision=decision,
        )


default_agent_registry = OrchestrationAgentRegistry()
default_router_bridge = RouterBridge()
