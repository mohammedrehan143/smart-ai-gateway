"""Configurable subscription tiers, usage limits, and billing readiness configuration."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List


DEFAULT_PLANS: List[Dict[str, Any]] = [
    {
        "id": "free",
        "name": "Free",
        "price_monthly_usd": 0,
        "monthly_request_limit": 1000,
        "byok_supported": True,
        "features": [
            "Limited monthly requests",
            "Basic model routing (Fast / Balanced)",
            "Basic usage analytics",
            "Offline draft preparation",
        ],
    },
    {
        "id": "developer",
        "name": "Developer",
        "price_monthly_usd": 19,
        "monthly_request_limit": 25000,
        "byok_supported": True,
        "features": [
            "Higher monthly usage limits",
            "Advanced routing (Strong / Expert + Orchestration)",
            "Response caching & cost-savings analytics",
            "Full CLI access & multilingual support",
        ],
    },
    {
        "id": "team",
        "name": "Team",
        "price_monthly_usd": 79,
        "monthly_request_limit": 150000,
        "byok_supported": True,
        "features": [
            "Shared workspaces",
            "Team usage & impact analytics",
            "Workflow collaboration & approvals",
            "Role-based access controls",
        ],
    },
    {
        "id": "enterprise",
        "name": "Enterprise",
        "price_monthly_usd": None,
        "price_label": "Custom",
        "monthly_request_limit": None,
        "byok_supported": True,
        "features": [
            "Advanced governance & custom limits",
            "Immutable audit logs",
            "Enterprise SSO & VPC integrations",
            "Dedicated SLA & support",
        ],
    },
]


def get_configured_plans() -> Dict[str, Any]:
    """Returns configurable pricing plans and billing integration status (no fake payment flow)."""
    raw_override = os.getenv("SMARTAI_PLANS_JSON", "").strip()
    plans = DEFAULT_PLANS
    if raw_override:
        try:
            parsed = json.loads(raw_override)
            if isinstance(parsed, list) and parsed:
                plans = parsed
        except Exception:
            pass

    billing_enabled = os.getenv("SMARTAI_BILLING_ENABLED", "false").strip().lower() == "true"
    return {
        "positioning": "One intelligent gateway to route, orchestrate and optimize AI workloads across multiple providers.",
        "billing_enabled": billing_enabled,
        "billing_status": "enabled" if billing_enabled else "not_yet_enabled",
        "byok_preserved": True,
        "plans": plans,
    }
