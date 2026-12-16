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


def test_cli_voice_opens_browser_without_api_key_and_stops_cleanly(capsys):
    mock_client = MagicMock()
    mock_client.base_url = "https://smart-ai-gateway.onrender.com"
    mock_client.api_key = "super-secret-api-key"
    mock_client.create_voice_session.return_value = {
        "session_id": "sess_123456",
        "status": "pending_browser",
        "active": True,
        "language": "en",
    }
    mock_client.stop_voice_session.return_value = {
        "session_id": "sess_123456",
        "status": "stopped",
        "active": False,
        "language": "en",
    }
    mock_client.get_voice_session.return_value = {
        "session_id": "sess_123456",
        "status": "active",
        "active": True,
        "language": "hi",
    }

    opened_urls = []
    state = VoiceState(language="en")

    handle_voice_command(
        "/voice",
        state=state,
        client=mock_client,
        browser_opener=lambda url: opened_urls.append(url) or True,
    )
    out = capsys.readouterr().out
    assert len(opened_urls) == 1
    assert "voice=1" in opened_urls[0]
    assert "voice_session=sess_123456" in opened_urls[0]
    assert "super-secret-api-key" not in opened_urls[0]
    assert "Confirm microphone activation in the browser" in out

    # Language switch syncs to session
    handle_voice_command("/voice language hindi", state=state, client=mock_client)
    assert state.language == "hi"
    mock_client.update_voice_session_language.assert_called_with("sess_123456", "hi")

    # Status
    handle_voice_command("/voice status", state=state, client=mock_client)
    status_out = capsys.readouterr().out
    assert "Session State:" in status_out
    assert "Hindi" in status_out

    # Stop
    handle_voice_command("/voice stop", state=state, client=mock_client)
    stop_out = capsys.readouterr().out
    assert state.active is False
    assert state.status == "stopped"
    assert "stopped via secure session control" in stop_out


def test_cli_voice_stop_instructs_browser_when_uncontrollable(capsys):
    state = VoiceState(language="en", active=False, session_id="")
    handle_voice_command("/voice stop", state=state, client=None)
    out = capsys.readouterr().out
    assert "browser" in out.lower()
    assert "stop" in out.lower()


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
