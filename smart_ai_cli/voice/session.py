"""Interactive continuous voice conversation session and /voice command router."""

from __future__ import annotations

import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from smart_ai_cli.agent_runner import AutonomousAgentRunner
from smart_ai_cli.classifier import classify_task_complexity
from smart_ai_cli.client import AuthenticationError, GatewayClient, GatewayClientError
from smart_ai_cli.config import default_config_manager
from smart_ai_cli.native_runner import execute_native_prompt
from smart_ai_cli.ui import console
from smart_ai_cli.voice.audio import AudioDeviceStatus, AudioEngine, AudioUnavailableError, check_audio_devices
from smart_ai_cli.voice.stt import SHRUTI_FILE, ShrutiSTT, STTUnavailableError, TranscriptionResult
from smart_ai_cli.voice.tts import TTSManager, TTSStatus, TTSUnavailableError

VOICE_INDENT = "    "
_HINDI_SYSTEM_HINT = (
    "[Voice Language: Hindi] Respond naturally in Hindi (Devanagari script, or Hinglish if the user spoke Hinglish). "
    "Preserve all technical terminology, programming syntax, filenames, and CLI commands in English without translating them."
)


def _lang_display_name(code: str) -> str:
    c = (code or "auto").lower()
    if c == "hi":
        return "Hindi"
    if c == "hinglish":
        return "Hinglish"
    if c == "en":
        return "English"
    return "Auto Detect"


@dataclass
class VoiceState:
    language: str = "auto"
    muted: bool = True
    active: bool = False
    capture_mode: str = "continuous"  # continuous | push
    execution_mode: str = "auto"
    intelligence_mode: str = "strong"
    policy: str = "adaptive"
    temperature: float = 0.2
    use_stream: bool = True
    pending_transcript: str = ""


def print_voice_help(indent: str = VOICE_INDENT) -> None:
    console.print(
        f"{indent}[bold cyan]Voice Mode Commands:[/]\n"
        f"{indent}  /voice                   - Start the native CLI voice agent (Shruti / Cactus Whistle)\n"
        f"{indent}  /voice stop              - Stop the active voice session and return to normal CLI\n"
        f"{indent}  /voice status            - Show voice engine, Shruti model, microphone, and TTS status\n"
        f"{indent}  /voice language          - Show current voice language\n"
        f"{indent}  /voice language <lang>   - Set language: english | hindi | hinglish | auto\n"
        f"{indent}  /voice push              - Enable push-to-talk mode\n"
        f"{indent}  /voice continuous        - Enable continuous listening mode\n"
        f"{indent}  /voice mute              - Mute spoken AI responses\n"
        f"{indent}  /voice unmute            - Unmute spoken AI responses\n"
        f"{indent}  /voice replay            - Replay the last spoken AI response\n"
        f"{indent}  /voice help              - Show this voice help message"
    )


def print_voice_status(
    state: VoiceState,
    mic_status: Optional[AudioDeviceStatus] = None,
    stt: Optional[ShrutiSTT] = None,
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
    stt_text = f"Shruti / Cactus Whistle ({SHRUTI_FILE}) - {stt_state}"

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
            tts_text = f"[bold green]Windows System TTS[/] (voices: {lang_str})"
        else:
            tts_text = f"[bold red]Unavailable[/] ({tts_status.mithi_error or 'No TTS engine'})"
    else:
        tts_text = f"{cfg.voice_tts_engine} (voice: {cfg.voice_tts_voice})"

    console.print(
        f"{indent}[bold cyan]Voice Status:[/]\n"
        f"{indent}  Voice Agent:    {'[bold green]ACTIVE[/]' if state.active else '[dim]Inactive[/]'}\n"
        f"{indent}  Capture Mode:   [bold]{state.capture_mode.title()}[/]\n"
        f"{indent}  Microphone:     {mic_text}\n"
        f"{indent}  STT Engine:     {stt_text}\n"
        f"{indent}  TTS Engine:     {tts_text}\n"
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
        stt: Optional[ShrutiSTT] = None,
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
        self.stt = stt or ShrutiSTT()
        self.tts = tts or TTSManager(
            engine=cfg.voice_tts_engine,
            voice=cfg.voice_tts_voice,
            speed=cfg.voice_speech_speed,
        )
        self.mic_status: Optional[AudioDeviceStatus] = None
        self.tts_status: Optional[TTSStatus] = None
        self._stdin_thread: Optional[threading.Thread] = None
        self._last_submitted_text: str = ""
        self._last_submitted_at: float = 0.0

    def initialize(self) -> bool:
        """Displays startup banner, checks microphone, and loads Shruti/Cactus + TTS."""
        console.print(
            f"\n{VOICE_INDENT}[bold cyan]╔══════════════════════════════════════════╗[/]\n"
            f"{VOICE_INDENT}[bold cyan]║        SMART AI GATEWAY - VOICE          ║[/]\n"
            f"{VOICE_INDENT}[bold cyan]╚══════════════════════════════════════════╝[/]\n\n"
            f"{VOICE_INDENT}Initializing voice engine..."
        )

        self.mic_status = check_audio_devices(
            input_device=self.cfg.voice_input_device,
            sample_rate=self.cfg.voice_sample_rate,
        )
        if not self.mic_status.available:
            console.print(
                f"{VOICE_INDENT}[bold red]✖[/] Microphone unavailable: {self.mic_status.error or 'No input device'}\n"
                f"{VOICE_INDENT}  [dim]Windows setup: pip install cactus-compute sounddevice numpy[/dim]"
            )
            return False

        console.print(f"{VOICE_INDENT}Loading Shruti model...")
        try:
            self.stt.initialize(on_status=lambda msg: console.print(f"{VOICE_INDENT}[dim]{msg}[/dim]"))
        except STTUnavailableError as exc:
            console.print(
                f"{VOICE_INDENT}[bold red]✖[/] Shruti speech recognition failed to load: {exc}\n"
                f"{VOICE_INDENT}  [dim]Windows setup: pip install cactus-compute sounddevice numpy[/dim]"
            )
            return False

        console.print(f"{VOICE_INDENT}Microphone initialized ({self.mic_status.input_device_name}).")
        if not self.state.muted:
            self.tts_status = self.tts.initialize()
            if self.tts_status.active_engine == "unavailable":
                console.print(
                    f"{VOICE_INDENT}[bold yellow]▲[/] TTS unavailable ({self.tts_status.mithi_error or 'no voice found'}). "
                    "Continuing with text-only responses."
                )
            elif self.tts_status.active_engine == "system":
                if self.state.language == "hi" and not self.tts_status.system_has_hi:
                    console.print(
                        f"{VOICE_INDENT}[bold yellow]▲[/] No Hindi system voice is installed; Hindi speech output will be skipped."
                    )

        self.state.active = True
        self.audio.reset_stop()
        output_mode = "Text Only (one-way voice input)" if self.state.muted else "Text + Spoken Output"
        console.print(
            f"\n{VOICE_INDENT}[bold green]Voice Agent: ACTIVE[/]\n"
            f"{VOICE_INDENT}Language: [bold magenta]{_lang_display_name(self.state.language)}[/]\n"
            f"{VOICE_INDENT}Execution Mode: [bold]{self.state.execution_mode.upper()}[/]\n"
            f"{VOICE_INDENT}Intelligence: [bold]{self.state.intelligence_mode.upper()}[/]\n"
            f"{VOICE_INDENT}Capture Mode: [bold]{self.state.capture_mode.title()}[/]\n"
            f"{VOICE_INDENT}Output Mode: [bold]{output_mode}[/]\n"
        )
        if self.state.capture_mode == "push":
            console.print(
                f"{VOICE_INDENT}[bold cyan]Push-to-talk ready.[/] [dim](Press Enter to start/stop speaking, say 'stop', or type /voice stop)[/dim]"
            )
        else:
            console.print(
                f"{VOICE_INDENT}[bold cyan]Listening...[/] [dim](Say 'stop', type /voice stop, or press Ctrl+C to return to normal CLI)[/dim]"
            )
        return True

    def stop(self) -> None:
        self.state.active = False
        self.audio.stop_all()
        try:
            self.tts.stop()
        except Exception:
            pass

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
                if self.state.capture_mode == "push":
                    console.print(f"{VOICE_INDENT}[dim]Press Enter to start speaking (or /voice stop)...[/dim]")
                    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
                        line = sys.stdin.readline().strip()
                        if line.startswith("/voice"):
                            handle_voice_command(line, state=self.state, session=self)
                            return self.state.active
                    release_evt = threading.Event()
                    console.print(f"{VOICE_INDENT}[bold red]● Recording...[/] [dim](Press Enter when done)[/dim]")
                    def _wait_release() -> None:
                        try:
                            sys.stdin.readline()
                        except Exception:
                            pass
                        release_evt.set()
                    if hasattr(sys.stdin, "isatty") and sys.stdin.isatty():
                        threading.Thread(target=_wait_release, daemon=True).start()
                    else:
                        release_evt.set()
                    audio_data = self.audio.capture_push_to_talk(release_evt, on_partial_audio=_on_partial)
                else:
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

        # Spoken "stop" command exits voice mode and returns to the normal CLI
        normalized_cmd = re.sub(r"[^\w\u0900-\u097F]+", "", recognized.lower())
        if normalized_cmd in ("stop", "स्टॉप"):
            console.print(f"\n{VOICE_INDENT}[bold yellow]Stop command recognized.[/] Returning to normal CLI...")
            self.stop()
            return False

        # Prevent accidental duplicate submissions within 2 seconds
        now = time.monotonic()
        if recognized == self._last_submitted_text and (now - self._last_submitted_at) < 2.0:
            return self.state.active
        self._last_submitted_text = recognized
        self._last_submitted_at = now
        self.state.pending_transcript = recognized

        lang_tag = result.language.upper()
        console.print(f"\n{VOICE_INDENT}[bold cyan]You ({lang_tag}):[/] {recognized}")

        reply: Optional[str] = None
        try:
            reply = self._execute_prompt(recognized)
            self.state.pending_transcript = ""
        except AuthenticationError as exc:
            console.print(f"{VOICE_INDENT}[bold red]✖[/] Authentication error: {exc} (Transcript preserved)")
            return self.state.active
        except GatewayClientError as exc:
            console.print(
                f"{VOICE_INDENT}[bold red]✖[/] Network/Gateway error (Render cold start or offline): {exc}. "
                "Transcript preserved — returning to listening..."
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


def handle_voice_command(
    user_input: str,
    state: VoiceState,
    client: Optional[GatewayClient] = None,
    agent_runner: Optional[AutonomousAgentRunner] = None,
    conversation: Optional[List[Dict[str, Any]]] = None,
    session: Optional[VoiceSession] = None,
    session_factory: Optional[Callable[..., VoiceSession]] = None,
) -> Optional[VoiceSession]:
    """Handles `/voice` and all `/voice <subcommand>` commands natively in the CLI."""
    parts = user_input.strip().split()
    sub = parts[1].lower() if len(parts) > 1 else ""

    if not sub:
        if session and session.state.active:
            console.print(f"{VOICE_INDENT}[dim]Voice mode is already active.[/dim]")
            return session
        if client is None or agent_runner is None or conversation is None:
            console.print(f"{VOICE_INDENT}[bold red]✖[/] Cannot start voice session without active chat context.")
            return session
        factory = session_factory or VoiceSession
        new_session = factory(
            client=client,
            agent_runner=agent_runner,
            conversation=conversation,
            state=state,
        )
        new_session.run()
        return new_session

    if sub == "stop":
        if session and session.state.active:
            session.stop()
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice agent stopped.")
        else:
            state.active = False
            console.print(f"{VOICE_INDENT}[dim]Voice mode is not active.[/dim]")
        return session

    if sub == "status":
        print_voice_status(
            state=state,
            mic_status=session.mic_status if session else None,
            stt=session.stt if session else None,
            tts=session.tts if session else None,
            tts_status=session.tts_status if session else None,
        )
        return session

    if sub in ("language", "lang"):
        if len(parts) < 3:
            console.print(
                f"{VOICE_INDENT}[bold cyan]Current Voice Language:[/] [bold magenta]{_lang_display_name(state.language)}[/]\n"
                f"{VOICE_INDENT}[dim]Usage: /voice language <english | hindi | hinglish | auto>[/dim]"
            )
            return session
        target = parts[2].lower()
        if target in ("english", "en"):
            state.language = "en"
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice language set to: [bold magenta]English[/]")
        elif target in ("hindi", "hi"):
            state.language = "hi"
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice language set to: [bold magenta]Hindi[/]")
        elif target in ("hinglish",):
            state.language = "hinglish"
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice language set to: [bold magenta]Hinglish (Auto)[/]")
        elif target in ("auto",):
            state.language = "auto"
            console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice language set to: [bold magenta]Auto Detect[/]")
        else:
            console.print(
                f"{VOICE_INDENT}[bold yellow]▲[/] Unsupported voice language '{parts[2]}'. "
                "Supported: english, hindi, hinglish, auto."
            )
        return session

    if sub == "push":
        state.capture_mode = "push"
        console.print(f"{VOICE_INDENT}[bold green]✔[/] Capture mode set to: [bold cyan]Push-to-Talk[/]")
        return session

    if sub == "continuous":
        state.capture_mode = "continuous"
        console.print(f"{VOICE_INDENT}[bold green]✔[/] Capture mode set to: [bold cyan]Continuous Listening[/]")
        return session

    if sub == "mute":
        state.muted = True
        if session:
            session.audio.interrupt_playback()
            session.tts.stop()
        console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice spoken responses [yellow]muted[/yellow].")
        return session

    if sub == "unmute":
        state.muted = False
        console.print(f"{VOICE_INDENT}[bold green]✔[/] Voice spoken responses [bold green]unmuted[/bold green].")
        return session

    if sub == "replay":
        if session and session.tts.last_text:
            session._speak_response(session.tts.last_text, lang=session.tts.last_lang)
        else:
            console.print(f"{VOICE_INDENT}[dim]No previous AI response to replay.[/dim]")
        return session

    if sub == "help":
        print_voice_help()
        return session

    console.print(f"{VOICE_INDENT}[bold yellow]▲[/] Unknown /voice subcommand '{sub}'.")
    print_voice_help()
    return session
