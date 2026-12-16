"""Local Speech-to-Text engine using faster-whisper (English, Hindi, and Hinglish)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


class STTUnavailableError(RuntimeError):
    """Raised when faster-whisper or its model fails to initialize."""


@dataclass
class TranscriptionResult:
    text: str
    language: str
    language_probability: float = 1.0
    is_partial: bool = False


DEFAULT_WHISPER_CACHE_DIR = Path(os.path.expanduser("~")) / ".smartai" / "models" / "whisper"


class FasterWhisperSTT:
    """Local chunked speech recognition via faster-whisper with VAD and local caching."""

    SUPPORTED_LANGUAGES = ("en", "hi")

    def __init__(
        self,
        model_size: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
        cache_dir: Optional[Path] = None,
    ):
        self.model_size = model_size
        self.device = device
        self.compute_type = compute_type
        self.cache_dir = cache_dir or DEFAULT_WHISPER_CACHE_DIR
        self._model: Any = None

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def initialize(self) -> None:
        """Loads the faster-whisper model locally, caching weights after first download."""
        if self._model is not None:
            return
        try:
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise STTUnavailableError(
                f"faster-whisper is not installed ({exc}). Install with: pip install 'smart-ai-gateway[voice]'"
            ) from exc

        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._model = WhisperModel(
                self.model_size,
                device=self.device,
                compute_type=self.compute_type,
                cpu_threads=2,
                num_workers=1,
                download_root=str(self.cache_dir),
            )
        except Exception as exc:
            raise STTUnavailableError(f"Failed to load faster-whisper model '{self.model_size}': {exc}") from exc

    def transcribe(
        self,
        audio: Any,
        language: Optional[str] = "en",
        is_partial: bool = False,
    ) -> TranscriptionResult:
        """Transcribes an in-memory float32 16kHz mono numpy array.

        - `language`: 'en', 'hi', or 'auto'/None for automatic language detection.
        - Always uses `task='transcribe'` to preserve Hindi Devanagari and English/Hinglish terms without translation.
        """
        if self._model is None:
            self.initialize()

        lang_arg: Optional[str] = None
        if language and language.lower() in self.SUPPORTED_LANGUAGES:
            lang_arg = language.lower()

        # Subtle technical/Hinglish prompt to preserve CLI flags, filenames, and programming terms
        initial_prompt = None
        if lang_arg == "hi":
            initial_prompt = "नमस्ते, Smart AI Gateway, Python, FastAPI, Git, CLI, main.py, config.json."
        elif lang_arg == "en":
            initial_prompt = "Smart AI Gateway, Python, FastAPI, Git, CLI, main.py, config.json."

        try:
            segments, info = self._model.transcribe(
                audio,
                language=lang_arg,
                task="transcribe",
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 400},
                beam_size=1 if is_partial else 5,
                initial_prompt=initial_prompt,
            )
            text = " ".join(seg.text.strip() for seg in segments if seg.text and seg.text.strip()).strip()
            detected_lang = getattr(info, "language", None) or lang_arg or "en"
            if detected_lang not in self.SUPPORTED_LANGUAGES:
                detected_lang = lang_arg or "en"
            prob = float(getattr(info, "language_probability", 1.0) or 1.0)
            return TranscriptionResult(
                text=text,
                language=detected_lang,
                language_probability=prob,
                is_partial=is_partial,
            )
        except Exception as exc:
            raise STTUnavailableError(f"Transcription failed: {exc}") from exc
