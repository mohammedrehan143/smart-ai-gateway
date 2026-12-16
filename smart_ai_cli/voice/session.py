"""Interactive continuous voice conversation session and /voice command router."""

from __future__ import annotations

import sys
import threading
import webbrowser
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode

from smart_ai_cli.agent_runner import AutonomousAgentRunner
from smart_ai_cli.classifier import classify_task_complexity
from smart_ai_cli.client import AuthenticationError, GatewayClient, GatewayClientError
from smart_ai_cli.config import default_config_manager
from smart_ai_cli.native_runner import execute_native_prompt
from smart_ai_cli.ui import console
from smart_ai_cli.voice.audio import AudioDeviceStatus, AudioEngine, AudioUnavailableError, check_audio_devices
from smart_ai_cli.voice.stt import FasterWhisperSTT, STTUnavailableError, TranscriptionResult
from smart_ai_cli.voice.tts import TTSManager, TTSStatus, TTSUnavailableError

VOICE_INDENT = "    "
_HINDI_SYSTEM_HINT = (
    "[Voice Language: Hindi] Respond naturally in Hindi (Devanagari script, or Hinglish if the user spoke Hinglish). "
    "Preserve all technical terminology, programming syntax, filenames, and CLI commands in English without translating them."
)


def _lang_display_name(code: str) -> str:
    c = (code or "en").lower()
    if c == "hi":
        return "Hindi"
    if c == "auto":
        return "Auto (English/Hindi)"
    return "English"


@dataclass
class VoiceState:
    language: str = "en"
    muted: bool = False
    active: bool = False
    execution_mode: str = "auto"
    intelligence_mode: str = "strong"
    policy: str = "adaptive"
    temperature: float = 0.2
    use_stream: bool = True
    session_id: str = ""
    session_url: str = ""
    status: str = "idle"
    browser_opened: bool = False


def print_voice_help(indent: str = VOICE_INDENT) -> None:
    console.print(
        f"{indent}[bold cyan]Voice Mode Commands:[/]\n"
        f"{indent}  /voice                   - Open the dashboard voice interface in your browser\n"
        f"{indent}  /voice stop              - Stop the active voice session\n"
        f"{indent}  /voice status            - Show voice session state and selected language\n"
        f"{indent}  /voice language english  - Switch voice language to English (en-IN)\n"
        f"{indent}  /voice language hindi    - Switch voice language to Hindi (hi-IN)\n"
        f"{indent}  /voice help              - Show this voice help message"
    )


def print_voice_status(
    state: VoiceState,
    mic_status: Optional[AudioDeviceStatus] = None,
    stt: Optional[FasterWhisperSTT] = None,
    tts: Optional[TTSManager] = None,
    tts_status: Optional[TTSStatus] = None,
    indent: str = VOICE_INDENT,
) -> None:
    cfg = default_config_manager.load_config()
    if mic_status is None:
        mic_status = check_audio_devices(input_device=cfg.voice_input_device, sample_rate=cfg.voice_sample_rate)

    mic_text = (
        f"[bold green]Ready[/] ({mic_status.input_device_name}, {mic_status.sample_rate} Hz)"
        if mic_status.available
        else f"[bold red]Unavailable[/] ({mic_status.error or 'No microphone'})"
    )
    stt_state = "Loaded" if (stt and stt.is_loaded) else "Lazy (loads on /voice)"
    stt_text = f"{cfg.voice_stt_engine} ({cfg.voice_stt_model_size}) - {stt_state}"

    if tts_status:
        if tts_status.active_engine == "mithi":
            tts_text = f"[bold green]Mithi v1 Edge[/] (voice: {cfg.voice_tts_voice})"
        elif tts_status.active_engine == "system":
            langs = []
            if tts_status.system_has_en:
                langs.append("en")
            if tts_status.system_has_hi:
                langs.append("hi")
            lang_str = ", ".join(langs) if langs else "none"
            tts_text = f"[yellow]System Fallback[/] (OS voices: {lang_str})"
        else:
            tts_text = f"[bold red]Unavailable[/] ({tts_status.mithi_error or 'No TTS engine'})"
    else:
        tts_text = f"{cfg.voice_tts_engine} (voice: {cfg.voice_tts_voice})"

    console.print(
        f"{indent}[bold cyan]Voice Status:[/]\n"
        f"{indent}  Active:         {'[bold green]Yes[/]' if state.active else '[dim]No[/]'}\n"
        f"{indent}  Microphone:     {mic_text}\n"
        f"{indent}  STT:            {stt_text}\n"
        f"{indent}  TTS:            {tts_text}\n"
        f"{indent}  Language:       [bold magenta]{_lang_display_name(state.language)}[/]\n"
        f"{indent}  Spoken Output:  {'[yellow]Muted[/]' if state.muted else '[bold green]Unmuted[/]'}\n"
        f"{indent}  Execution Mode: [bold]{state.execution_mode.upper()}[/]\n"
        f"{indent}  Intelligence:   [bold]{state.intelligence_mode.upper()}[/]"
    )


class VoiceSession:
    """Continuous voice conversation loop integrated with Smart AI Gateway."""

    def __init__(
        self,
        client: GatewayClient,
        agent_runner: AutonomousAgentRunner,
        conversation: List[Dict[str, Any]],
        state: Optional[VoiceState] = None,
        audio_engine: Optional[AudioEngine] = None,
        stt: Optional[FasterWhisperSTT] = None,
        tts: Optional[TTSManager] = None,
    ):
        cfg = default_config_manager.load_config()
        self.cfg = cfg
        self.client = client
        self.agent_runner = agent_runner
        self.conversation = conversation
        self.state = state or VoiceState(
            language=cfg.voice_language,
            execution_mode=cfg.execution_mode,
            intelligence_mode=cfg.default_mode,
            policy=cfg.default_policy,
            temperature=cfg.default_temperature,
            use_stream=cfg.stream_output,
        )
        self.audio = audio_engine or AudioEngine(
            sample_rate=cfg.voice_sample_rate,
            input_device=cfg.voice_input_device,
            vad_sensitivity=cfg.voice_vad_sensitivity,
        )
        self.stt = stt or FasterWhisperSTT(model_size=cfg.voice_stt_model_size)
        self.tts = tts or TTSManager(
            engine=cfg.voice_tts_engine,
            voice=cfg.voice_tts_voice,
            speed=cfg.voice_speech_speed,
        )
        self.mic_status: Optional[AudioDeviceStatus] = None
        self.tts_status: Optional[TTSStatus] = None
        self._stdin_thread: Optional[threading.Thread] = None

    def initialize(self) -> bool:
        """Displays startup banner, checks microphone, and loads STT + TTS models."""
        console.print(
            f"\n{VOICE_INDENT}[bold cyan]SMART AI VOICE MODE[/]\n\n"
            f"{VOICE_INDENT}- Status: Initializing\n"
            f"{VOICE_INDENT}- Microphone: Checking\n"
            f"{VOICE_INDENT}- Speech recognition: Loading\n"
            f"{VOICE_INDENT}- Speech output: Loading\n"
            f"{VOICE_INDENT}- Language: {_lang_display_name(self.state.language)}\n"
            f"{VOICE_INDENT}- Execution mode: {self.state.execution_mode.upper()}\n"
            f"{VOICE_INDENT}- Intelligence: {self.state.intelligence_mode.upper()}\n"
        )

        self.mic_status = check_audio_devices(
            input_device=self.cfg.voice_input_device,
            sample_rate=self.cfg.voice_sample_rate,
        )
        if not self.mic_status.available:
            console.print(
                f"{VOICE_INDENT}[bold red]✖[/] Microphone unavailable: {self.mic_status.error or 'No input device'}"
            )
            return False

        self.tts_status = self.tts.initialize()

        try:
            self.stt.initialize()
        except STTUnavailableError as exc:
            console.print(f"{VOICE_INDENT}[bold red]✖[/] Speech recognition failed to load: {exc}")
            return False
        if self.tts_status.active_engine == "unavailable":
            console.print(
                f"{VOICE_INDENT}[bold yellow]▲[/] TTS unavailable ({self.tts_status.mithi_error or 'no voice found'}). "
                "Continuing with text-only responses."
            )
        elif self.tts_status.active_engine == "system":
            console.print(
                f"{VOICE_INDENT}[bold yellow]▲[/] Mithi TTS unavailable ({self.tts_status.mithi_error}); "
                "using system speech fallback."
            )
            if self.state.language == "hi" and not self.tts_status.system_has_hi:
                console.print(
                    f"{VOICE_INDENT}[bold yellow]▲[/] No Hindi system voice is installed; Hindi speech output will be skipped."
                )

        self.state.active = True
        self.audio.reset_stop()
        console.print(f"{VOICE_INDENT}[bold green]Voice mode activated.[/]\n")
        console.print(f"{VOICE_INDENT}[bold cyan]Listening... Speak now.[/] [dim](Type /voice stop or press Ctrl+C to exit)[/dim]")
        return True

    def stop(self) -> None:
        self.state.active = False
        self.audio.stop_all()

    def _sync_language_hint(self) -> None:
        """Ensures conversation system prompt reflects Hindi voice preference without duplicating hints."""
        if not self.conversation:
            return
        sys_msg = self.conversation[0]
        if sys_msg.get("role") != "system":
            return
        content = str(sys_msg.get("content") or "")
        has_hint = _HINDI_SYSTEM_HINT in content
        if self.state.language == "hi" and not has_hint:
            sys_msg["content"] = f"{content}\n\n{_HINDI_SYSTEM_HINT}"
        elif self.state.language != "hi" and has_hint:
            sys_msg["content"] = content.replace(f"\n\n{_HINDI_SYSTEM_HINT}", "").replace(_HINDI_SYSTEM_HINT, "")

    def _execute_prompt(self, prompt_text: str) -> Optional[str]:
        """Routes transcribed prompt through the existing Smart AI Gateway execution pipeline."""
        run_orchestration = False
        if self.state.execution_mode == "orchestrate":
            run_orchestration = True
        elif self.state.execution_mode == "auto":
            console.print(f"{VOICE_INDENT}[bold cyan][SMART AI][/] Analyzing task...")
            classification = classify_task_complexity(prompt_text)
            run_orchestration = classification.execution_mode == "orchestrate"
            mode_label = "ORCHESTRATION" if run_orchestration else "NORMAL"
            console.print(
                f"{VOICE_INDENT}[bold cyan][SMART AI][/] Auto-mode selected: [bold]{mode_label}[/] ({classification.reason})"
            )

        if run_orchestration:
            return execute_native_prompt(
                prompt_text,
                mode="orchestrate",
                client=self.client,
                intelligence_mode=self.state.intelligence_mode,
                skip_analysis_banner=(self.state.execution_mode == "auto"),
            )

        self._sync_language_hint()
        prev_len = len(self.conversation)
        self.agent_runner.execute_interactive_turn(
            user_input=prompt_text,
            conversation=self.conversation,
            policy=self.state.policy,
            mode=self.state.intelligence_mode,
            temperature=self.state.temperature,
            use_stream=self.state.use_stream,
            indent=4,
        )
        self._sync_language_hint()
        if len(self.conversation) > prev_len and self.conversation[-1].get("role") == "assistant":
            return str(self.conversation[-1].get("content") or "")
        return None

    def _speak_response(self, text: str, lang: str) -> None:
        if self.state.muted or not text or not text.strip():
            return
        if self.tts_status and self.tts_status.active_engine == "unavailable":
            return

        console.print(f"{VOICE_INDENT}[dim cyan]Speaking... (Ctrl+C to interrupt)[/dim cyan]")
        try:
            res = self.tts.synthesize_or_speak(text, lang=lang)
            if res is not None:
                audio_arr, sr = res
                completed = self.audio.play_audio(audio_arr, sample_rate=sr, allow_interrupt=True)
                if not completed:
                    console.print(f"{VOICE_INDENT}[dim]Speech interrupted.[/dim]")
        except TTSUnavailableError as exc:
            console.print(f"{VOICE_INDENT}[bold yellow]▲[/] Speech output skipped: {exc}")
        except AudioUnavailableError as exc:
            console.print(f"{VOICE_INDENT}[bold yellow]▲[/] Audio playback failed: {exc}")

    def process_turn(self, pre_captured_audio: Optional[Any] = None) -> bool:
        """Runs a single listen -> transcribe -> gateway -> speak turn. Returns False if session should stop."""
        if not self.state.active:
            return False

        audio_data = pre_captured_audio
        if audio_data is None:
            def _on_partial(chunk: Any) -> None:
                try:
                    partial = self.stt.transcribe(chunk, language=self.state.language, is_partial=True)
                    if partial.text:
                        console.print(f"{VOICE_INDENT}[dim](partial) {partial.text}[/dim]")
                except Exception:
                    pass

            try:
                audio_data = self.audio.capture_utterance(on_partial_audio=_on_partial)
            except AudioUnavailableError as exc:
                console.print(f"{VOICE_INDENT}[bold red]✖[/] Microphone error: {exc}")
                self.stop()
                return False

        if not self.state.active or audio_data is None:
            return self.state.active

        try:
            result: TranscriptionResult = self.stt.transcribe(
                audio_data,
                language=self.state.language,
                is_partial=False,
            )
        except STTUnavailableError as exc:
            console.print(f"{VOICE_INDENT}[bold red]✖[/] Transcription error: {exc}. Returning to listening...")
            return self.state.active

        recognized = (result.text or "").strip()
        if not recognized:
            return self.state.active

        lang_tag = result.language.upper()
        console.print(f"\n{VOICE_INDENT}[bold cyan]You ({lang_tag}):[/] {recognized}")

        reply: Optional[str] = None
        try:
            reply = self._execute_prompt(recognized)
        except AuthenticationError as exc:
            console.print(f"{VOICE_INDENT}[bold red]✖[/] Authentication error: {exc}")
            return self.state.active
        except GatewayClientError as exc:
            console.print(
                f"{VOICE_INDENT}[bold red]✖[/] Network/Gateway error: {exc}. Recovering and returning to listening..."
            )
            return self.state.active
        except Exception as exc:
            console.print(f"{VOICE_INDENT}[bold red]✖[/] Execution error: {exc}")
            return self.state.active

        if reply:
            speak_lang = self.state.language if self.state.language in ("en", "hi") else result.language
            self._speak_response(reply, lang=speak_lang)

        return self.state.active

    def _start_command_listener(self) -> None:
        """Allows typing /voice stop, /voice mute, /voice language hindi, etc. during active listening."""
        if not (hasattr(sys.stdin, "isatty") and sys.stdin.isatty()):
            return

        def _reader() -> None:
            while self.state.active:
                try:
                    line = sys.stdin.readline()
                except Exception:
                    break
                if not line:
                    break
                cmd = line.strip()
                if cmd.startswith("/voice"):
                    handle_voice_command(
                        cmd,
                        state=self.state,
                        session=self,
                    )

        self._stdin_thread = threading.Thread(target=_reader, daemon=True)
        self._stdin_thread.start()

    def run(self) -> None:
        """Runs the continuous voice conversation loop until stopped."""
        if not self.initialize():
            return

        self._start_command_listener()
        try:
            while self.state.active:
                try:
                    keep_going = self.process_turn()
                    if not keep_going:
                        break
                    if self.state.active:
                        console.print(f"\n{VOICE_INDENT}[bold cyan]Listening... Speak now.[/]")
                except KeyboardInterrupt:
                    if self.audio.is_speaking:
                        self.audio.interrupt_playback()
                        console.print(f"\n{VOICE_INDENT}[dim]Playback interrupted. Listening...[/dim]")
                    else:
                        console.print(f"\n{VOICE_INDENT}[dim]Stopping voice mode...[/dim]")
                        self.stop()
                        break
        finally:
            self.stop()
            console.print(f"{VOICE_INDENT}[dim]Voice mode stopped. Returned to normal CLI.[/dim]\n")


def _normalize_voice_lang(code: str) -> str:
    c = (code or "en").lower().strip()
    return "hi" if c in ("hi", "hindi") else "en"


def _build_voice_dashboard_url(base_url: str, language: str, session_id: str = "") -> str:
    clean_base = (base_url or "http://localhost:8000").rstrip("/")
    params: Dict[str, str] = {"voice": "1", "lang": _normalize_voice_lang(language)}
    if session_id:
        params["voice_session"] = session_id
    return f"{clean_base}/?{urlencode(params)}"


def open_browser_voice_session(
    state: VoiceState,
    client: Optional[GatewayClient] = None,
    browser_opener: Callable[[str], bool] = webbrowser.open,
    indent: str = VOICE_INDENT,
) -> None:
    """Opens the dashboard's browser-native voice interface without passing any API key in the URL."""
    cfg = default_config_manager.load_config()
    base_url = getattr(client, "base_url", None) or cfg.gateway_url
    lang = _normalize_voice_lang(state.language)
    state.language = lang

    session_id = ""
    activation_status = "Pending browser confirmation"
    if client is not None:
        try:
            created = client.create_voice_session(language=lang)
            session_id = str(created.get("session_id") or "")
            state.session_id = session_id
            state.status = str(created.get("status") or "pending_browser")
            state.active = bool(created.get("active", True))
        except Exception as exc:
            activation_status = f"Dashboard opened (session control unavailable: {exc})"
            state.status = "pending_browser"
            state.active = True
    else:
        state.status = "pending_browser"
        state.active = True

    url = _build_voice_dashboard_url(base_url, lang, session_id=session_id)
    state.session_url = url

    opened = False
    try:
        opened = bool(browser_opener(url))
    except Exception:
        opened = False
    state.browser_opened = opened

    console.print(
        f"{indent}[bold cyan]SMART AI VOICE INTERFACE (Browser-Native)[/]\n"
        f"{indent}  Voice URL:         [link={url}]{url}[/link]\n"
        f"{indent}  Activation Status: [bold green]{activation_status}[/]"
        + (" [dim](browser launched)[/dim]\n" if opened else " [yellow](open URL manually in your browser)[/yellow]\n")
        + f"{indent}  Language:          [bold magenta]{_lang_display_name(lang)} ({'hi-IN' if lang == 'hi' else 'en-IN'})[/]\n"
        f"{indent}  Authentication:    Uses your existing dashboard login/session (no API key in URL).\n"
        f"{indent}  [bold yellow]Action Required:[/]   Microphone capture runs in your browser, not the CLI.\n"
        f"{indent}                     Confirm microphone activation in the browser by clicking the Mic button."
    )


def stop_browser_voice_session(
    state: VoiceState,
    client: Optional[GatewayClient] = None,
    indent: str = VOICE_INDENT,
) -> None:
    """Stops the active browser voice session via secure session control, or instructs the user."""
    if state.session_id and client is not None:
        try:
            resp = client.stop_voice_session(state.session_id)
            state.active = bool(resp.get("active", False))
            state.status = str(resp.get("status") or "stopped")
            console.print(
                f"{indent}[bold green]✔[/] Voice session [dim]{state.session_id[:8]}[/dim] stopped via secure session control."
            )
            return
        except Exception as exc:
            state.active = False
            state.status = "unknown"
            console.print(
                f"{indent}[bold yellow]▲[/] Could not reach browser voice session control ({exc}).\n"
                f"{indent}  Please stop the voice session directly in your browser (click ⏹ Stop)."
            )
            return

    state.active = False
    state.status = "stopped"
    console.print(
        f"{indent}[bold yellow]▲[/] No remotely controllable browser voice session is registered.\n"
        f"{indent}  If voice is currently running in your browser, please click ⏹ Stop in the dashboard."
    )


def print_browser_voice_status(
    state: VoiceState,
    client: Optional[GatewayClient] = None,
    indent: str = VOICE_INDENT,
) -> None:
    """Displays voice session state and selected language."""
    if state.session_id and client is not None:
        try:
            remote = client.get_voice_session(state.session_id)
            state.status = str(remote.get("status") or state.status)
            state.active = bool(remote.get("active", state.active))
            if remote.get("language") in ("en", "hi"):
                state.language = remote["language"]
        except Exception:
            pass

    console.print(
        f"{indent}[bold cyan]Voice Status:[/]\n"
        f"{indent}  Session State:  [bold]{state.status}[/] ({'Active' if state.active else 'Inactive'})\n"
        f"{indent}  Language:       [bold magenta]{_lang_display_name(state.language)}[/]\n"
        f"{indent}  Audio Capture:  Browser (Web Speech API — CLI does not capture microphone audio)\n"
        + (f"{indent}  Voice URL:      {state.session_url}\n" if state.session_url else "")
        + f"{indent}  Execution Mode: [bold]{state.execution_mode.upper()}[/]\n"
        f"{indent}  Intelligence:   [bold]{state.intelligence_mode.upper()}[/]"
    )


def handle_voice_command(
    user_input: str,
    state: VoiceState,
    client: Optional[GatewayClient] = None,
    agent_runner: Optional[AutonomousAgentRunner] = None,
    conversation: Optional[List[Dict[str, Any]]] = None,
    session: Optional[VoiceSession] = None,
    session_factory: Optional[Callable[..., VoiceSession]] = None,
    browser_opener: Callable[[str], bool] = webbrowser.open,
) -> Optional[VoiceSession]:
    """Handles `/voice` and all `/voice <subcommand>` commands without conflicting with /mode or /intelligence."""
    parts = user_input.strip().split()
    sub = parts[1].lower() if len(parts) > 1 else ""

    if not sub:
        if session_factory is not None and client is not None and agent_runner is not None and conversation is not None:
            factory = session_factory
            new_session = factory(
                client=client,
                agent_runner=agent_runner,
                conversation=conversation,
                state=state,
            )
            new_session.run()
            return new_session
        open_browser_voice_session(state=state, client=client, browser_opener=browser_opener)
        return session

    if sub == "stop":
        if session and session.state.active:
            session.stop()
        elif state.session_id or state.active:
            stop_browser_voice_session(state=state, client=client)
        else:
            state.active = False
            state.status = "stopped"
            console.print(
                f"{indent_or_default()}Voice session is not active in CLI. "
                "If a browser voice tab is open, stop it directly in the browser (click ⏹ Stop)."
            )
        return session

    if sub == "status":
        if session is not None:
            print_voice_status(
                state=state,
                mic_status=session.mic_status,
                stt=session.stt,
                tts=session.tts,
                tts_status=session.tts_status,
            )
        else:
            print_browser_voice_status(state=state, client=client)
        return session

    if sub in ("language", "lang"):
        if len(parts) < 3:
            console.print(
                f"{VOICE_INDENT}[bold yellow]▲[/] Usage: /voice language <english | hindi> "
                f"(Current: [bold cyan]{_lang_display_name(state.language)}[/bold cyan])"
            )
            return session
        target = parts[2].lower()
        if target in ("english", "en"):
            state.language = "en"
            if state.session_id and client is not None:
                try:
                    client.update_voice_session_language(state.session_id, "en")
                except Exception:
                    pass
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice language set to: [bold magenta]English (en-IN)[/]")
        elif target in ("hindi", "hi"):
            state.language = "hi"
            if state.session_id and client is not None:
                try:
                    client.update_voice_session_language(state.session_id, "hi")
                except Exception:
                    pass
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice language set to: [bold magenta]Hindi (hi-IN)[/]")
        else:
            console.print(
                f"{VOICE_INDENT}[bold yellow]▲[/] Unsupported voice language '{parts[2]}'. "
                "Supported languages: english, hindi."
            )
        return session

    if sub == "mute":
        state.muted = True
        if session:
            session.audio.interrupt_playback()
        console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice spoken responses [yellow]muted[/yellow].")
        return session

    if sub == "unmute":
        state.muted = False
        console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice spoken responses [bold green]unmuted[/bold green].")
        return session

    if sub == "help":
        print_voice_help()
        return session

    console.print(f"{VOICE_INDENT}[bold yellow]▲[/] Unknown /voice subcommand '{sub}'.")
    print_voice_help()
    return session


def indent_or_default() -> str:
    return VOICE_INDENT
