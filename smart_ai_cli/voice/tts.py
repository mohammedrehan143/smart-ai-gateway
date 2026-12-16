"""Local Text-to-Speech via Mithi v1 Edge (Oomni/mithi-v1-edge) with language-aware system fallback."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple


class TTSUnavailableError(RuntimeError):
    """Raised when no compatible TTS engine or language voice is available."""


MITHI_REPO_ID = "Oomni/mithi-v1-edge"
MITHI_VOICES = (
    "charvi",
    "ahana",
    "vaidehi",
    "malini",
    "jahnavi",
    "satvik",
    "anirban",
    "nakul",
    "vasant",
    "siddhant",
)
MITHI_SUPPORTED_LANGUAGES = ("en", "hi")
DEFAULT_MITHI_CACHE_DIR = Path(os.path.expanduser("~")) / ".smartai" / "models" / "mithi-v1-edge"


def clean_text_for_speech(text: str) -> str:
    """Strips markdown formatting and code blocks for natural spoken output."""
    if not text:
        return ""
    cleaned = re.sub(r"```[\s\S]*?```", " code block ", text)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"[*_#>~]+", " ", cleaned)
    cleaned = re.sub(r"\[([^\]]+)\]\([^\)]+\)", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _adjust_audio_speed(audio: Any, speed: float) -> Any:
    """Time-scales a 1-D numpy audio array when speech_speed != 1.0."""
    if abs(speed - 1.0) < 0.05:
        return audio
    import numpy as np

    samples = np.asarray(audio, dtype=np.float32).flatten()
    if len(samples) < 2:
        return samples
    new_len = max(1, int(len(samples) / speed))
    old_idx = np.linspace(0, len(samples) - 1, num=len(samples))
    new_idx = np.linspace(0, len(samples) - 1, num=new_len)
    return np.interp(new_idx, old_idx, samples).astype(np.float32)


@dataclass
class SystemVoiceInfo:
    name: str
    culture: str
    lang: str


@dataclass
class TTSStatus:
    active_engine: str
    mithi_available: bool
    mithi_error: Optional[str] = None
    system_voices: List[SystemVoiceInfo] = field(default_factory=list)
    system_has_en: bool = False
    system_has_hi: bool = False


class MithiTTS:
    """Wrapper around Oomni/mithi-v1-edge (Apache-2.0, 24 kHz mono, Hindi & English)."""

    SAMPLE_RATE = 24000

    def __init__(self, cache_dir: Optional[Path] = None, device: str = "cpu"):
        self.cache_dir = cache_dir or DEFAULT_MITHI_CACHE_DIR
        self.device = device
        self._model: Any = None
        self._sample_rate = self.SAMPLE_RATE

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def initialize(self) -> None:
        """Downloads (if not cached) and loads Mithi v1 Edge locally."""
        if self._model is not None:
            return

        try:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            import torch
            torch.set_num_threads(2)
            import transformers  # noqa: F401
            import safetensors  # noqa: F401
            import sentencepiece  # noqa: F401
            from huggingface_hub import snapshot_download
        except ImportError as exc:
            raise TTSUnavailableError(
                f"Mithi v1 Edge dependencies not installed ({exc}). Install with: pip install 'smart-ai-gateway[voice]'"
            ) from exc

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            run_py = self.cache_dir / "run.py"
            if not run_py.exists():
                snapshot_download(
                    repo_id=MITHI_REPO_ID,
                    local_dir=str(self.cache_dir),
                    allow_patterns=["run.py", "config.json", "*.safetensors", "indic_encoder/*", "LICENSE"],
                )

            if not run_py.exists():
                raise TTSUnavailableError(f"Mithi run.py not found in {self.cache_dir}")

            spec = importlib.util.spec_from_file_location("mithi_v1_edge_run", str(run_py))
            if spec is None or spec.loader is None:
                raise TTSUnavailableError("Unable to create module spec for Mithi run.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            mithi_cls = getattr(module, "Mithi")
            self._sample_rate = int(getattr(module, "SR", self.SAMPLE_RATE))
            self._model = mithi_cls(model_dir=str(self.cache_dir), device=self.device)
        except TTSUnavailableError:
            raise
        except Exception as exc:
            raise TTSUnavailableError(f"Failed to initialize Mithi v1 Edge: {exc}") from exc

    def synthesize(
        self,
        text: str,
        lang: str = "en",
        voice: str = "charvi",
        speed: float = 1.0,
    ) -> Tuple[Any, int]:
        """Synthesizes speech as (float32 numpy array, sample_rate)."""
        if self._model is None:
            self.initialize()

        norm_lang = lang.lower() if lang else "en"
        if norm_lang not in MITHI_SUPPORTED_LANGUAGES:
            norm_lang = "en"

        norm_voice = (voice or "charvi").lower()
        if norm_voice not in MITHI_VOICES:
            norm_voice = "charvi"

        cleaned = clean_text_for_speech(text)
        if not cleaned:
            import numpy as np

            return np.zeros(0, dtype=np.float32), self._sample_rate

        audio = self._model.synthesize(cleaned, lang=norm_lang, voice=norm_voice)
        if abs(speed - 1.0) >= 0.05:
            audio = _adjust_audio_speed(audio, speed)
        return audio, self._sample_rate


class SystemTTSFallback:
    """OS-native speech synthesis fallback with strict language voice verification."""

    def __init__(self) -> None:
        self._voices_cache: Optional[List[SystemVoiceInfo]] = None
        self._active_proc: Optional[subprocess.Popen] = None

    def stop(self) -> None:
        proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._active_proc = None

    def get_installed_voices(self, refresh: bool = False) -> List[SystemVoiceInfo]:
        if self._voices_cache is not None and not refresh:
            return self._voices_cache

        voices: List[SystemVoiceInfo] = []
        if sys.platform.startswith("win"):
            ps_cmd = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$s.GetInstalledVoices() | ForEach-Object { "
                "$v = $_.VoiceInfo; Write-Output ($v.Name + '|' + $v.Culture.Name) }"
            )
            try:
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if proc.returncode == 0:
                    for line in proc.stdout.splitlines():
                        if "|" in line:
                            name, culture = line.split("|", 1)
                            lang_code = culture.strip().split("-")[0].lower()
                            voices.append(SystemVoiceInfo(name=name.strip(), culture=culture.strip(), lang=lang_code))
            except Exception:
                pass
        self._voices_cache = voices
        return voices

    def find_voice_for_language(self, lang: str) -> Optional[SystemVoiceInfo]:
        target = (lang or "en").lower().split("-")[0]
        for v in self.get_installed_voices():
            if v.lang == target:
                return v
        return None

    def speak(self, text: str, lang: str = "en", speed: float = 1.0) -> None:
        """Speaks text using an OS voice matching `lang`. Never substitutes English for Hindi."""
        norm_lang = (lang or "en").lower().split("-")[0]
        voice = self.find_voice_for_language(norm_lang)
        if voice is None:
            lang_name = "Hindi" if norm_lang == "hi" else "English"
            raise TTSUnavailableError(
                f"No {lang_name} system speech voice is installed on this OS "
                f"(will not substitute another language)."
            )

        cleaned = clean_text_for_speech(text)
        if not cleaned:
            return

        if sys.platform.startswith("win"):
            rate = max(-10, min(10, int(round((speed - 1.0) * 5))))
            safe_voice = voice.name.replace("'", "''")
            # Pass text via environment variable to avoid PowerShell quoting/injection issues
            env = os.environ.copy()
            env["SMARTAI_TTS_TEXT"] = cleaned[:2000]
            ps_cmd = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                f"$s.SelectVoice('{safe_voice}'); "
                f"$s.Rate = {rate}; "
                "$s.Speak($env:SMARTAI_TTS_TEXT)"
            )
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self._active_proc = proc
            try:
                _, stderr = proc.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                self.stop()
                raise TTSUnavailableError("System TTS timed out.")
            finally:
                if self._active_proc is proc:
                    self._active_proc = None
            if proc.returncode not in (0, -15, 1):
                raise TTSUnavailableError(f"System TTS failed: {(stderr or '').strip()}")
        else:
            raise TTSUnavailableError(f"System TTS fallback not supported for '{norm_lang}' on platform {sys.platform}.")


class TTSManager:
    """Unified TTS orchestrator: prefers Mithi v1 Edge, falls back to verified OS voices."""

    def __init__(
        self,
        engine: str = "auto",
        voice: str = "charvi",
        speed: float = 1.0,
        cache_dir: Optional[Path] = None,
    ):
        self.engine = engine
        self.voice = voice
        self.speed = speed
        self.mithi = MithiTTS(cache_dir=cache_dir)
        self.system = SystemTTSFallback()
        self.active_engine: str = "uninitialized"
        self.mithi_error: Optional[str] = None
        self.last_text: str = ""
        self.last_lang: str = "en"

    def stop(self) -> None:
        self.system.stop()

    def initialize(self) -> TTSStatus:
        """Initializes the configured TTS engine and inspects system fallback voices."""
        voices = self.system.get_installed_voices()
        has_en = any(v.lang == "en" for v in voices)
        has_hi = any(v.lang == "hi" for v in voices)

        if self.engine in ("auto", "mithi"):
            try:
                self.mithi.initialize()
                self.active_engine = "mithi"
                self.mithi_error = None
                return TTSStatus(
                    active_engine="mithi",
                    mithi_available=True,
                    system_voices=voices,
                    system_has_en=has_en,
                    system_has_hi=has_hi,
                )
            except Exception as exc:
                self.mithi_error = str(exc)
                if self.engine == "mithi":
                    self.active_engine = "unavailable"
                    return TTSStatus(
                        active_engine="unavailable",
                        mithi_available=False,
                        mithi_error=self.mithi_error,
                        system_voices=voices,
                        system_has_en=has_en,
                        system_has_hi=has_hi,
                    )

        # Fallback to system TTS
        if has_en or has_hi:
            self.active_engine = "system"
        else:
            self.active_engine = "unavailable"

        return TTSStatus(
            active_engine=self.active_engine,
            mithi_available=False,
            mithi_error=self.mithi_error,
            system_voices=voices,
            system_has_en=has_en,
            system_has_hi=has_hi,
        )

    def synthesize_or_speak(
        self,
        text: str,
        lang: str = "en",
        voice: Optional[str] = None,
        speed: Optional[float] = None,
    ) -> Optional[Tuple[Any, int]]:
        """Returns (audio, sample_rate) when using Mithi, or speaks directly via system fallback (returns None)."""
        chosen_voice = voice or self.voice
        chosen_speed = speed if speed is not None else self.speed

        self.last_text = text
        self.last_lang = lang
        if self.active_engine == "mithi":
            try:
                return self.mithi.synthesize(text, lang=lang, voice=chosen_voice, speed=chosen_speed)
            except Exception as exc:
                self.mithi_error = str(exc)
                # Fall through to system fallback if in auto mode
                if self.engine == "mithi":
                    raise TTSUnavailableError(f"Mithi TTS synthesis failed: {exc}") from exc

        self.system.speak(text, lang=lang, speed=chosen_speed)
        return None
