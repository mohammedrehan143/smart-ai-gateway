"""Automated tests for Smart AI Gateway English + Hindi Voice System (mocked audio/models)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from smart_ai_cli.voice.audio import AudioDeviceStatus, VoiceActivityDetector
from smart_ai_cli.voice.session import VoiceSession, VoiceState, handle_voice_command
from smart_ai_cli.voice.stt import ShrutiSTT, STTUnavailableError, TranscriptionResult
from smart_ai_cli.voice.tts import (
    SystemTTSFallback,
    SystemVoiceInfo,
    TTSManager,
    TTSStatus,
    TTSUnavailableError,
    clean_text_for_speech,
)


def _make_mock_session(
    execution_mode: str = "auto",
    intelligence_mode: str = "strong",
    language: str = "en",
    mic_available: bool = True,
    stt_fail_init: bool = False,
    tts_engine: str = "mithi",
):
    client = MagicMock()
    agent_runner = MagicMock()
    conversation = []

    def _fake_turn(user_input, conversation, policy, mode, temperature, use_stream, indent):
        conversation.append({"role": "user", "content": user_input})
        conversation.append({"role": "assistant", "content": f"Reply to: {user_input}"})

    agent_runner.execute_interactive_turn.side_effect = _fake_turn

    audio = MagicMock()
    audio.is_speaking = False
    audio.play_audio.return_value = True

    stt = MagicMock(spec=ShrutiSTT)
    stt.is_loaded = not stt_fail_init
    if stt_fail_init:
        stt.initialize.side_effect = STTUnavailableError("mock stt init error")

    tts = MagicMock(spec=TTSManager)
    if tts_engine == "mithi":
        tts.initialize.return_value = TTSStatus(active_engine="mithi", mithi_available=True)
        tts.synthesize_or_speak.return_value = ([0.1, 0.2], 24000)
    elif tts_engine == "unavailable":
        tts.initialize.return_value = TTSStatus(
            active_engine="unavailable", mithi_available=False, mithi_error="missing"
        )
        tts.synthesize_or_speak.side_effect = TTSUnavailableError("TTS unavailable")
    else:
        tts.initialize.return_value = TTSStatus(
            active_engine="system", mithi_available=False, mithi_error="no torch", system_has_en=True, system_has_hi=False
        )
        tts.synthesize_or_speak.return_value = None

    state = VoiceState(
        language=language,
        muted=False,
        execution_mode=execution_mode,
        intelligence_mode=intelligence_mode,
    )
    session = VoiceSession(
        client=client,
        agent_runner=agent_runner,
        conversation=conversation,
        state=state,
        audio_engine=audio,
        stt=stt,
        tts=tts,
    )
    return session, client, agent_runner, audio, stt, tts


def test_voice_activation_banner_and_stop(capsys):
    session, *_ = _make_mock_session(execution_mode="auto", intelligence_mode="strong", language="en")
    with patch(
        "smart_ai_cli.voice.session.check_audio_devices",
        return_value=AudioDeviceStatus(available=True, input_device_name="Mock Mic", sample_rate=16000),
    ):
        ok = session.initialize()
    assert ok is True
    assert session.state.active is True
    out = capsys.readouterr().out
    assert "SMART AI GATEWAY - VOICE" in out
    assert "Initializing voice engine..." in out
    assert "Loading Shruti model..." in out
    assert "Microphone initialized" in out
    assert "Voice Agent: ACTIVE" in out
    assert "Language: English" in out
    assert "Execution Mode: AUTO" in out
    assert "Intelligence: STRONG" in out
    assert "Listening..." in out

    handle_voice_command("/voice stop", state=session.state, session=session)
    assert session.state.active is False
    session.audio.stop_all.assert_called_once()


def test_voice_status_language_mute_unmute_help(capsys):
    session, *_ = _make_mock_session()
    with patch(
        "smart_ai_cli.voice.session.check_audio_devices",
        return_value=AudioDeviceStatus(available=True, input_device_name="Mock Mic", sample_rate=16000),
    ):
        handle_voice_command("/voice status", state=session.state, session=session)
        out = capsys.readouterr().out
        assert "Voice Status:" in out
        assert "Mock Mic" in out

    handle_voice_command("/voice language hindi", state=session.state, session=session)
    assert session.state.language == "hi"

    handle_voice_command("/voice language hinglish", state=session.state, session=session)
    assert session.state.language == "hinglish"

    handle_voice_command("/voice language auto", state=session.state, session=session)
    assert session.state.language == "auto"

    handle_voice_command("/voice language english", state=session.state, session=session)
    assert session.state.language == "en"

    handle_voice_command("/voice push", state=session.state, session=session)
    assert session.state.capture_mode == "push"

    handle_voice_command("/voice continuous", state=session.state, session=session)
    assert session.state.capture_mode == "continuous"

    handle_voice_command("/voice mute", state=session.state, session=session)
    assert session.state.muted is True

    handle_voice_command("/voice unmute", state=session.state, session=session)
    assert session.state.muted is False

    handle_voice_command("/voice help", state=session.state, session=session)
    help_out = capsys.readouterr().out
    assert "/voice stop" in help_out
    assert "/voice language" in help_out
    assert "hindi" in help_out


def test_english_transcription_and_speech_output():
    session, _, agent_runner, audio, stt, tts = _make_mock_session(execution_mode="normal", language="en")
    session.state.active = True
    stt.transcribe.return_value = TranscriptionResult(text="What is Python?", language="en", is_partial=False)

    keep = session.process_turn(pre_captured_audio=[0.1, 0.2, 0.3])
    assert keep is True
    agent_runner.execute_interactive_turn.assert_called_once()
    tts.synthesize_or_speak.assert_called_once_with("Reply to: What is Python?", lang="en")
    audio.play_audio.assert_called_once()


def test_hindi_transcription_preserves_devanagari_and_speaks_hindi():
    session, _, agent_runner, audio, stt, tts = _make_mock_session(execution_mode="normal", language="hi")
    session.state.active = True
    hindi_text = "पायथन क्या है?"
    stt.transcribe.return_value = TranscriptionResult(text=hindi_text, language="hi", is_partial=False)

    keep = session.process_turn(pre_captured_audio=[0.1, 0.2, 0.3])
    assert keep is True
    assert session.conversation[0]["content"] == hindi_text
    tts.synthesize_or_speak.assert_called_once_with(f"Reply to: {hindi_text}", lang="hi")
    audio.play_audio.assert_called_once()


def test_hinglish_input_preserves_technical_terms():
    session, _, agent_runner, audio, stt, tts = _make_mock_session(execution_mode="normal", language="hi")
    session.state.active = True
    hinglish = "main.py file mein FastAPI route debug करो"
    stt.transcribe.return_value = TranscriptionResult(text=hinglish, language="hi", is_partial=False)

    keep = session.process_turn(pre_captured_audio=[0.1, 0.2, 0.3])
    assert keep is True
    assert session.conversation[0]["content"] == hinglish


def test_microphone_unavailable_graceful_failure(capsys):
    session, *_ = _make_mock_session()
    with patch(
        "smart_ai_cli.voice.session.check_audio_devices",
        return_value=AudioDeviceStatus(available=False, error="No microphone input device detected."),
    ):
        ok = session.initialize()
    assert ok is False
    assert session.state.active is False
    assert "Microphone unavailable" in capsys.readouterr().out


def test_tts_unavailable_continues_with_text(capsys):
    session, _, agent_runner, audio, stt, tts = _make_mock_session(
        execution_mode="normal", tts_engine="unavailable"
    )
    with patch(
        "smart_ai_cli.voice.session.check_audio_devices",
        return_value=AudioDeviceStatus(available=True, input_device_name="Mock Mic"),
    ):
        ok = session.initialize()
    assert ok is True
    stt.transcribe.return_value = TranscriptionResult(text="Hello", language="en")
    keep = session.process_turn(pre_captured_audio=[0.1, 0.2])
    assert keep is True
    agent_runner.execute_interactive_turn.assert_called_once()
    audio.play_audio.assert_not_called()


def test_system_tts_never_substitutes_english_for_hindi():
    fallback = SystemTTSFallback()
    fallback._voices_cache = [SystemVoiceInfo(name="Microsoft Zira Desktop", culture="en-US", lang="en")]
    assert fallback.find_voice_for_language("en") is not None
    assert fallback.find_voice_for_language("hi") is None

    try:
        fallback.speak("नमस्ते", lang="hi")
        assert False, "Expected TTSUnavailableError when no Hindi voice exists"
    except TTSUnavailableError as exc:
        assert "Hindi" in str(exc)


def test_stt_failure_recovers_and_keeps_listening(capsys):
    session, _, agent_runner, _, stt, _ = _make_mock_session(execution_mode="normal")
    session.state.active = True
    stt.transcribe.side_effect = STTUnavailableError("corrupt chunk")

    keep = session.process_turn(pre_captured_audio=[0.1, 0.2])
    assert keep is True
    agent_runner.execute_interactive_turn.assert_not_called()
    assert "Transcription error" in capsys.readouterr().out


def test_interrupted_speech_reports_cleanly(capsys):
    session, _, _, audio, stt, _ = _make_mock_session(execution_mode="normal")
    session.state.active = True
    stt.transcribe.return_value = TranscriptionResult(text="Tell me a long story", language="en")
    audio.play_audio.return_value = False

    keep = session.process_turn(pre_captured_audio=[0.1, 0.2])
    assert keep is True
    assert "Speech interrupted." in capsys.readouterr().out


def test_continuous_conversation_preserves_history():
    session, _, agent_runner, _, stt, _ = _make_mock_session(execution_mode="normal")
    session.state.active = True
    stt.transcribe.side_effect = [
        TranscriptionResult(text="First question", language="en"),
        TranscriptionResult(text="Second question", language="en"),
    ]
    assert session.process_turn(pre_captured_audio=[0.1]) is True
    assert session.process_turn(pre_captured_audio=[0.2]) is True
    assert len(session.conversation) == 4
    assert session.conversation[0]["content"] == "First question"
    assert session.conversation[2]["content"] == "Second question"


def test_execution_modes_normal_auto_and_orchestrate():
    # Normal
    s_norm, _, runner_norm, _, stt_norm, _ = _make_mock_session(execution_mode="normal")
    s_norm.state.active = True
    stt_norm.transcribe.return_value = TranscriptionResult(text="Hi", language="en")
    s_norm.process_turn(pre_captured_audio=[0.1])
    runner_norm.execute_interactive_turn.assert_called_once()

    # Auto -> simple prompt routes to normal
    s_auto, _, runner_auto, _, stt_auto, _ = _make_mock_session(execution_mode="auto")
    s_auto.state.active = True
    stt_auto.transcribe.return_value = TranscriptionResult(text="What is 2+2?", language="en")
    s_auto.process_turn(pre_captured_audio=[0.1])
    runner_auto.execute_interactive_turn.assert_called_once()

    # Orchestrate -> calls execute_native_prompt
    s_orch, client_orch, runner_orch, _, stt_orch, tts_orch = _make_mock_session(
        execution_mode="orchestrate", intelligence_mode="strong"
    )
    s_orch.state.active = True
    stt_orch.transcribe.return_value = TranscriptionResult(text="Build a microservice", language="en")
    with patch("smart_ai_cli.voice.session.execute_native_prompt", return_value="Orchestration done") as mock_exec:
        s_orch.process_turn(pre_captured_audio=[0.1])
        mock_exec.assert_called_once_with(
            "Build a microservice",
            mode="orchestrate",
            client=client_orch,
            intelligence_mode="strong",
            skip_analysis_banner=False,
        )
        tts_orch.synthesize_or_speak.assert_called_once_with("Orchestration done", lang="en")
    runner_orch.execute_interactive_turn.assert_not_called()


def test_network_failure_during_ai_response_recovers(capsys):
    from smart_ai_cli.client import GatewayClientError

    session, _, agent_runner, _, stt, _ = _make_mock_session(execution_mode="normal")
    session.state.active = True
    stt.transcribe.return_value = TranscriptionResult(text="Hello", language="en")
    agent_runner.execute_interactive_turn.side_effect = GatewayClientError("Connection timed out")

    keep = session.process_turn(pre_captured_audio=[0.1])
    assert keep is True
    normalized = " ".join(capsys.readouterr().out.split())
    assert "returning to listening" in normalized


def test_existing_cli_commands_remain_compatible():
    from typer.testing import CliRunner
    from smart_ai_cli.main import app

    runner = CliRunner()
    res = runner.invoke(app, ["--help"])
    assert res.exit_code == 0
    assert "chat" in res.output
    assert "ask" in res.output


def test_shruti_stt_transcribe_and_stream():
    stt = ShrutiSTT()
    fake_model = MagicMock()
    fake_model.transcribe.return_value = {
        "text": "नमस्ते Python",
        "language": "hi",
        "ttft_ms": 11.2,
        "decode_tps": 42.0,
    }
    fake_model.stream.return_value = [
        {"text": "Hello", "pending": "world", "language": "en", "pass_ms": 5.0},
        {"text": "world", "pending": "", "language": "en", "pass_ms": 3.0},
    ]
    stt._model = fake_model

    res = stt.transcribe([0.0, 0.1], language="hi", is_partial=False)
    assert res.text == "नमस्ते Python"
    assert res.language == "hi"
    _, kwargs = fake_model.transcribe.call_args
    assert kwargs["language"] == "hi"

    # Hinglish / auto passes language=None so Shruti auto-detects mixed speech
    stt.transcribe([0.0, 0.1], language="hinglish")
    _, kw_hinglish = fake_model.transcribe.call_args
    assert kw_hinglish["language"] is None

    streamed = list(stt.stream_transcribe([[0.0] * 16000, [0.0] * 16000], language="auto"))
    assert len(streamed) == 2
    assert streamed[-1].text == "Hello world"
    assert streamed[-1].is_partial is False


def test_dashboard_voice_controls_present():
    root = Path(__file__).resolve().parents[2]
    html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    js = (root / "app" / "static" / "voice.js").read_text(encoding="utf-8")
    for elem_id in (
        "voice-mic-btn",
        "voice-state-pill",
        "voice-stop-btn",
        "voice-mute-btn",
        "voice-lang-select",
        "voice-speaker-select",
        "voice-live-transcript",
    ):
        assert elem_id in html
    assert "LANG_TO_BCP47" in js
    assert "getVoicesForLanguage" in js
    assert "stopAll" in js


def test_clean_text_and_vad_basics():
    import numpy as np

    cleaned = clean_text_for_speech("Here is `code`: ```python\nprint(1)\n``` **done**")
    assert "code block" in cleaned
    assert "**" not in cleaned

    vad = VoiceActivityDetector(sensitivity=0.5)
    assert vad.is_speech(np.zeros(480, dtype=np.float32)) is False
    assert vad.is_speech(np.full(480, 0.2, dtype=np.float32)) is True


def test_one_way_voice_input_default_text_only_and_spoken_stop(capsys):
    # Default VoiceState is one-way (muted=True): recognizes speech, returns text, keeps listening
    default_state = VoiceState(language="en")
    assert default_state.muted is True

    session, _, agent_runner, audio, stt, tts = _make_mock_session(language="en")
    session.state.muted = True
    session.state.active = True
    stt.transcribe.return_value = TranscriptionResult(text="Hello gateway", language="en")

    keep = session.process_turn(pre_captured_audio=[0.1] * 1600)
    assert keep is True
    agent_runner.execute_interactive_turn.assert_called_once()
    tts.synthesize_or_speak.assert_not_called()

    # Spoken "stop" exits voice mode and does not call the LLM
    agent_runner.execute_interactive_turn.reset_mock()
    stt.transcribe.return_value = TranscriptionResult(text="Stop.", language="en")
    keep_after_stop = session.process_turn(pre_captured_audio=[0.1] * 1600)
    assert keep_after_stop is False
    assert session.state.active is False
    agent_runner.execute_interactive_turn.assert_not_called()
    out = capsys.readouterr().out
    assert "Stop command recognized" in out
