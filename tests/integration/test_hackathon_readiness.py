"""Integration & unit tests for Hackathon Readiness (Phases 1-6)."""

from __future__ import annotations

import uuid
import pytest
from httpx import ASGITransport, AsyncClient

from app.domain.multilingual import (
    build_multilingual_instruction,
    detect_language_from_text,
    is_mixed_language,
    normalize_language_code,
)
from app.main import app


def test_multilingual_detection_and_mixed_language_instructions():
    assert normalize_language_code("Hindi") == "hi"
    assert normalize_language_code("kn-IN") == "kn"
    assert detect_language_from_text("Explain REST APIs") == "en"
    assert detect_language_from_text("पायथन में REST API कैसे बनाएं?") == "hi"
    assert detect_language_from_text("ಕನ್ನಡದಲ್ಲಿ Python API ವಿವರಿಸಿ") == "kn"
    assert detect_language_from_text("Python kya hai aur kaise kaam karta hai?") == "hi"
    assert detect_language_from_text("Python hege kelasa madutte?") == "kn"

    assert is_mixed_language("पायथन में REST API कैसे बनाएं?") is True
    assert is_mixed_language("Python kya hai?") is True
    assert is_mixed_language("Explain REST APIs") is False

    # English default needs no extra translation instruction
    assert build_multilingual_instruction(None, "Explain caching") is None
    assert build_multilingual_instruction("en", "Explain caching") is None

    # Hindi & Kannada instructions preserve technical terms and code
    hi_inst = build_multilingual_instruction("hi", "Python kya hai?")
    assert hi_inst is not None
    assert "Hindi" in hi_inst
    assert "Preserve all technical terminology" in hi_inst

    kn_inst = build_multilingual_instruction("kn", "ಕನ್ನಡದಲ್ಲಿ REST API")
    assert kn_inst is not None
    assert "Kannada" in kn_inst
    assert "Preserve all technical terminology" in kn_inst


@pytest.mark.asyncio
async def test_multilingual_chat_and_orchestration_endpoints():
    transport = ASGITransport(app=app)
    headers = {"X-Gateway-Key": "dev-gateway-key"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Languages endpoint
        lang_res = await client.get("/api/v1/languages")
        assert lang_res.status_code == 200
        codes = {lang_item["code"] for lang_item in lang_res.json()["languages"]}
        assert {"en", "hi", "kn"}.issubset(codes)

        # 2. English, Hindi, Kannada, and mixed-language /v1/chat
        for lang, prompt in (
            ("en", "Explain caching in one sentence."),
            ("hi", "पायथन में caching क्या है?"),
            ("kn", "ಕನ್ನಡದಲ್ಲಿ caching ಎಂದರೇನು?"),
            ("hi", "Python mein async/await kaise use karo?"),
        ):
            r = await client.post(
                "/v1/chat",
                headers=headers,
                json={"messages": [{"role": "user", "content": prompt}], "language": lang},
            )
            assert r.status_code == 200
            data = r.json()
            assert data["choices"][0]["message"]["content"]

        # 3. Multilingual orchestration workflow
        orch_res = await client.post(
            "/api/v1/orchestration/execute",
            headers=headers,
            json={
                "objective": "Design a REST API in Python",
                "user_preference": "strong",
                "language": "kn",
                "require_approval_for_sensitive": False,
            },
        )
        assert orch_res.status_code == 200
        wf = orch_res.json()
        assert wf["shared_context"].get("language") == "kn"
        assert wf["status"] in ("COMPLETED", "AWAITING_APPROVAL")


@pytest.mark.asyncio
async def test_offline_pwa_assets_and_idempotency_deduplication():
    transport = ASGITransport(app=app)
    headers = {"X-Gateway-Key": "dev-gateway-key"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for asset in ("/manifest.json", "/sw.js", "/static/offline.js", "/static/voice.js"):
            r = await client.get(asset)
            assert r.status_code == 200, f"Expected 200 for {asset}"

        idem_key = f"test_idem_{uuid.uuid4().hex[:8]}"
        req_headers = {**headers, "Idempotency-Key": idem_key, "X-Offline-Sync": "true"}
        payload = {
            "objective": "Summarize offline sync architecture",
            "user_preference": "balanced",
            "require_approval_for_sensitive": False,
        }
        r1 = await client.post("/api/v1/orchestration/execute", headers=req_headers, json=payload)
        assert r1.status_code == 200
        wf1 = r1.json()

        # Retry with the same Idempotency-Key must return exact same workflow_id without re-executing
        r2 = await client.post("/api/v1/orchestration/execute", headers=req_headers, json=payload)
        assert r2.status_code == 200
        wf2 = r2.json()
        assert wf2["workflow_id"] == wf1["workflow_id"]


@pytest.mark.asyncio
async def test_accessibility_voice_ui_and_landing_page():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ui_res = await client.get("/")
        assert ui_res.status_code == 200
        html = ui_res.text
        for marker in (
            'rel="manifest"',
            "/static/offline.js",
            "/static/voice.js",
            "skip-link",
            ":focus-visible",
            "prefers-reduced-motion",
            'role="dialog"',
            'aria-modal="true"',
            'aria-live="polite"',
            'id="lang-select"',
            'id="voice-mic-btn"',
            'id="tts-toggle-btn"',
            'id="net-status-badge"',
        ):
            assert marker in html

        landing_res = await client.get("/landing")
        assert landing_res.status_code == 200
        assert "One intelligent gateway to route, orchestrate and optimize AI workloads" in landing_res.text

        plans_res = await client.get("/api/v1/plans")
        assert plans_res.status_code == 200
        plans_data = plans_res.json()
        assert plans_data["billing_enabled"] is False
        assert plans_data["byok_preserved"] is True
        tier_names = [p["name"] for p in plans_data["plans"]]
        assert tier_names == ["Free", "Developer", "Team", "Enterprise"]


@pytest.mark.asyncio
async def test_impact_metrics_and_real_user_feedback_persistence():
    transport = ASGITransport(app=app)
    headers = {"X-Gateway-Key": "dev-gateway-key"}

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Submit real-user feedback
        fb_res = await client.post(
            "/api/v1/feedback",
            headers=headers,
            json={
                "participant_id": "P-TEST-01",
                "user_category": "developer",
                "task_attempted": "Run Hindi prompt and view impact dashboard",
                "completed": True,
                "time_taken_sec": 42.5,
                "problems_encountered": "",
                "feedback_text": "Clear multilingual output",
                "rating": 5,
                "suggested_improvement": "Add Tamil support",
            },
        )
        assert fb_res.status_code == 201

        list_res = await client.get("/api/v1/feedback", headers=headers)
        assert list_res.status_code == 200
        assert any(i["participant_id"] == "P-TEST-01" for i in list_res.json()["items"])

        # Impact metrics must reflect real DB records
        imp_res = await client.get("/api/v1/impact/metrics", headers=headers)
        assert imp_res.status_code == 200
        m = imp_res.json()
        for key in (
            "total_requests",
            "successful_requests",
            "failed_requests",
            "total_workflows",
            "workflow_completion_rate",
            "avg_latency_ms",
            "total_tokens",
            "estimated_expenditure_usd",
            "estimated_savings_usd",
            "baseline_methodology",
            "model_distribution",
            "provider_distribution",
            "cache_hit_rate",
            "fallback_count",
            "offline_requests_synced",
            "feedback_count",
            "avg_satisfaction_rating",
        ):
            assert key in m
        assert m["feedback_count"] >= 1
        assert m["avg_satisfaction_rating"] is not None
