"""Tests for Render Free optimized voice session control API, CLI browser delegation, and frontend assets."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from smart_ai_cli.voice.session import VoiceState, handle_voice_command


def test_voice_session_endpoints_require_auth_when_key_configured(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "GATEWAY_API_KEY", "test-secret-key")
    client = TestClient(app)

    unauth = client.post("/v1/voice/sessions", json={"language": "en"})
    assert unauth.status_code == 401

    auth = client.post(
        "/v1/voice/sessions",
        json={"language": "hi"},
        headers={"Authorization": "Bearer test-secret-key"},
    )
    assert auth.status_code == 201
    data = auth.json()
    assert data["language"] == "hi"
    assert data["status"] == "pending_browser"
    assert data["active"] is True
    sid = data["session_id"]

    # Activate
    act = client.post(
        f"/v1/voice/sessions/{sid}/activate",
        headers={"Authorization": "Bearer test-secret-key"},
    )
    assert act.status_code == 200
    assert act.json()["status"] == "active"

    # Update language
    lang = client.post(
        f"/v1/voice/sessions/{sid}/language",
        json={"language": "en"},
        headers={"Authorization": "Bearer test-secret-key"},
    )
    assert lang.status_code == 200
    assert lang.json()["language"] == "en"

    # Get status
    got = client.get(
        f"/v1/voice/sessions/{sid}",
        headers={"Authorization": "Bearer test-secret-key"},
    )
    assert got.status_code == 200
    assert got.json()["active"] is True

    # Stop
    stopped = client.post(
        f"/v1/voice/sessions/{sid}/stop",
        headers={"Authorization": "Bearer test-secret-key"},
    )
    assert stopped.status_code == 200
    assert stopped.json()["status"] == "stopped"
    assert stopped.json()["active"] is False


def test_voice_session_not_found_returns_404(monkeypatch):
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(settings, "GATEWAY_API_KEY", "test-secret-key")
    client = TestClient(app)
    res = client.get(
        "/v1/voice/sessions/nonexistent-session-id",
        headers={"Authorization": "Bearer test-secret-key"},
    )
    assert res.status_code == 404


def test_no_large_speech_models_loaded_in_backend():
    for forbidden in ("faster_whisper", "kokoro", "torch", "sounddevice"):
        assert forbidden not in sys.modules


def test_cli_voice_native_commands_do_not_redirect_to_browser(capsys):
    state = VoiceState(language="auto")

    handle_voice_command("/voice language hinglish", state=state)
    assert state.language == "hinglish"

    handle_voice_command("/voice push", state=state)
    assert state.capture_mode == "push"

    handle_voice_command("/voice continuous", state=state)
    assert state.capture_mode == "continuous"

    handle_voice_command("/voice status", state=state)
    status_out = capsys.readouterr().out
    assert "Voice Status:" in status_out
    assert "Shruti / Cactus Whistle" in status_out

    handle_voice_command("/voice stop", state=state)
    stop_out = capsys.readouterr().out
    assert "not active" in stop_out.lower()


def test_frontend_voice_assets_have_render_free_guards():
    root = Path(__file__).resolve().parents[2]
    voice_js = (root / "app" / "static" / "voice.js").read_text(encoding="utf-8")
    index_html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")

    for token in (
        "SpeechRecognition",
        "webkitSpeechRecognition",
        "en-IN",
        "hi-IN",
        "speechSynthesis",
        "getVoices",
        "MAX_CONSECUTIVE_ERRORS",
        "MAX_FAST_RESTARTS",
        "setRate",
        "interrupted",
    ):
        assert token in voice_js

    for token in (
        "voice-speed-select",
        "fetchWithColdStartRetry",
        "smartai_prompt_draft",
        "voice-privacy-note",
        "voice-controls-bar",
    ):
        assert token in index_html
