"""Lightweight deterministic task complexity classifier for Smart AI CLI Auto Mode."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Literal


@dataclass
class TaskClassification:
    """Result of evaluating whether a prompt needs single-turn chat or multi-agent orchestration."""

    execution_mode: Literal["normal", "orchestrate"]
    score: int
    reason: str
    signals: List[str] = field(default_factory=list)
    estimated_subtasks: int = 1


_CAPABILITY_PATTERNS = {
    "research": re.compile(r"\b(research|competitor|market|survey|investigate|compare|benchmark)\b", re.I),
    "analysis": re.compile(r"\b(analyze|analysis|evaluate|audit|trade-?off|architecture|design)\b", re.I),
    "coding": re.compile(r"\b(build|implement|create|develop|refactor|full-?stack|backend|frontend|api|database|auth)\b", re.I),
    "writing": re.compile(r"\b(report|document|write|draft|specification|proposal)\b", re.I),
    "verification": re.compile(r"\b(review|verify|test|validate|security)\b", re.I),
}

_DEPENDENCY_MARKERS = re.compile(
    r"\b(and then|then|after that|based on|followed by|finally|with authentication|and review|and test|and generate)\b",
    re.I,
)

_ACTION_VERBS = re.compile(
    r"\b(research|collect|gather|analyze|build|implement|design|prepare|generate|write|review|verify|test|deploy|compare)\b",
    re.I,
)

_SYSTEM_DOMAINS = re.compile(
    r"\b(full-?stack|frontend|backend|database|authentication|auth|api|deployment|monitoring|cache|ui)\b",
    re.I,
)


def classify_task_complexity(prompt: str) -> TaskClassification:
    """Deterministically classifies whether a prompt benefits from multi-agent DAG orchestration.

    Evaluates distinct subtasks, multi-capability needs, dependency markers,
    research/analysis/coding/verification requirements, and parallelizability—
    never relying solely on prompt length.
    """
    text = (prompt or "").strip()
    if not text:
        return TaskClassification(
            execution_mode="normal",
            score=0,
            reason="Empty prompt routed to normal mode.",
            signals=[],
            estimated_subtasks=1,
        )

    signals: List[str] = []
    score = 0

    # 1. Distinct capabilities required
    matched_caps = [name for name, pat in _CAPABILITY_PATTERNS.items() if pat.search(text)]
    if len(matched_caps) >= 3:
        score += 3
        signals.append(f"multi_capability:{'+'.join(matched_caps)}")
    elif len(matched_caps) == 2:
        score += 2
        signals.append(f"dual_capability:{'+'.join(matched_caps)}")

    # 2. Distinct action verbs / subtasks
    verbs = list({m.group(0).lower() for m in _ACTION_VERBS.finditer(text)})
    if len(verbs) >= 3:
        score += 2
        signals.append(f"multi_subtask_verbs:{len(verbs)}")
    elif len(verbs) == 2:
        score += 1
        signals.append(f"dual_subtask_verbs:{len(verbs)}")

    # 3. Sequential / dependency markers or comma-separated multi-part goals
    if _DEPENDENCY_MARKERS.search(text):
        score += 1
        signals.append("dependency_markers")

    # 4. Research + analysis or coding + verification pairs (parallel/review value)
    if "research" in matched_caps and ("analysis" in matched_caps or "writing" in matched_caps):
        score += 1
        signals.append("research_synthesis_pipeline")
    if "coding" in matched_caps and ("verification" in matched_caps or "analysis" in matched_caps):
        score += 1
        signals.append("build_and_verify_pipeline")

    # 5. Multi-domain architecture components (e.g., frontend + database + auth)
    domains = list({m.group(0).lower() for m in _SYSTEM_DOMAINS.finditer(text)})
    if len(domains) >= 3:
        score += 2
        signals.append(f"multi_domain:{'+'.join(domains[:4])}")

    est_subtasks = max(1, len(verbs), len(matched_caps), len(domains))

    if score >= 3:
        return TaskClassification(
            execution_mode="orchestrate",
            score=score,
            reason=(
                f"Detected multi-step task ({est_subtasks} subtasks/capabilities: "
                f"{', '.join(matched_caps) or 'multi-stage'}); using DAG orchestration."
            ),
            signals=signals,
            estimated_subtasks=est_subtasks,
        )

    return TaskClassification(
        execution_mode="normal",
        score=score,
        reason="Single-step or conversational request; using direct gateway routing.",
        signals=signals,
        estimated_subtasks=1,
    )
