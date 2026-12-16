"""Local Speech-to-Text engine using Shruti (Cactus Whistle) for English, Hindi, and Hinglish."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional


class STTUnavailableError(RuntimeError):
    """Raised when Shruti / Cactus Whistle or its model fails to initialize."""


@dataclass
class TranscriptionResult:
    text: str
    language: str
    language_probability: float = 1.0
    is_partial: bool = False
    pending: str = ""
    pass_ms: float = 0.0


SHRUTI_REPO = "udgamlabs/Shruti"
SHRUTI_FILE = "shruti.cact"
SHRUTI_SHA256 = "b189e954aaed4a9fd41acbad3ac05e486381e96325b22a4c695b9ea5153d7065"
SHRUTI_SIZE_BYTES = 29546527
DEFAULT_SHRUTI_KEYWORDS = ["Smart AI Gateway", "Python", "FastAPI", "Git", "CLI"]


def _configure_runtime_env() -> None:
    """Apply low-RAM Windows & privacy defaults before importing cactus / huggingface_hub."""
    os.environ.setdefault("CACTUS_TELEMETRY", "0")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


def _verify_sha256(path: Path, expected_sha256: str) -> None:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    actual = digest.hexdigest()
    if actual != expected_sha256:
        raise STTUnavailableError(
            f"Shruti model checksum mismatch at {path} (got {actual}, expected {expected_sha256}). "
            "Delete the corrupted file and retry."
        )


def resolve_shruti_model_path(
    repo_id: str = SHRUTI_REPO,
    filename: str = SHRUTI_FILE,
    expected_sha256: str = SHRUTI_SHA256,
    on_status: Optional[Callable[[str], None]] = None,
) -> Path:
    """Return local cached path to shruti.cact, downloading once from Hugging Face if needed."""
    _configure_runtime_env()
    try:
        from huggingface_hub import hf_hub_download
    except ImportError as exc:
        raise STTUnavailableError(
            f"huggingface_hub / cactus-compute is not installed ({exc}). "
            "Install with: pip install cactus-compute"
        ) from exc

    # 1. Try local cache first so we never re-download on launch and work offline
    try:
        cached = hf_hub_download(repo_id=repo_id, filename=filename, local_files_only=True)
        path = Path(cached)
        _verify_sha256(path, expected_sha256)
        if on_status:
            on_status(f"Loaded cached Shruti model ({path.name})")
        return path
    except STTUnavailableError:
        raise
    except Exception:
        pass

    # 2. Download once from Hugging Face Hub
    if on_status:
        on_status(f"Downloading Shruti model ({filename}, ~29.5 MB, once)...")
    try:
        downloaded = hf_hub_download(repo_id=repo_id, filename=filename)
        path = Path(downloaded)
        _verify_sha256(path, expected_sha256)
        if on_status:
            on_status(f"Shruti model cached locally at {path}")
        return path
    except STTUnavailableError:
        raise
    except Exception as exc:
        raise STTUnavailableError(
            f"Failed to download Shruti model '{filename}' from '{repo_id}': {exc}"
        ) from exc


def normalize_shruti_language(language: Optional[str]) -> Optional[str]:
    """Map CLI language settings to Cactus Whistle language parameter.

    - 'en' / 'english' -> 'en' (use only for all-English speech)
    - 'hi' / 'hindi' -> 'hi'
    - 'hinglish' / 'auto' / None -> None (automatic detection for Hindi + English + Hinglish)
    """
    if not language:
        return None
    norm = language.strip().lower()
    if norm in ("en", "english"):
        return "en"
    if norm in ("hi", "hindi"):
        return "hi"
    if norm in ("hinglish", "auto"):
        return None
    return None


class ShrutiSTT:
    """Local speech recognition via Shruti (.cact) on the native Cactus Whistle runtime."""

    SUPPORTED_LANGUAGES = ("en", "hi", "hinglish", "auto")

    def __init__(
        self,
        repo_id: str = SHRUTI_REPO,
        filename: str = SHRUTI_FILE,
        expected_sha256: str = SHRUTI_SHA256,
        model_path: Optional[Path] = None,
    ):
        self.repo_id = repo_id
        self.filename = filename
        self.expected_sha256 = expected_sha256
        self.model_path = model_path
        self._model: Any = None

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def initialize(self, on_status: Optional[Callable[[str], None]] = None) -> None:
        """Load the quantized Shruti model into the native Cactus Whistle runtime once."""
        if self._model is not None:
            return
        _configure_runtime_env()
        try:
            from cactus import Whistle
        except ImportError as exc:
            raise STTUnavailableError(
                f"cactus-compute is not installed ({exc}). "
                "Install with: pip install cactus-compute sounddevice numpy"
            ) from exc

        resolved = self.model_path or resolve_shruti_model_path(
            repo_id=self.repo_id,
            filename=self.filename,
            expected_sha256=self.expected_sha256,
            on_status=on_status,
        )
        self.model_path = Path(resolved)

        try:
            if on_status:
                on_status("Initializing Cactus Whistle runtime...")
            self._model = Whistle(str(self.model_path))
        except Exception as exc:
            raise STTUnavailableError(
                f"Failed to initialize Shruti/Whistle model '{self.model_path}': {exc}"
            ) from exc

    def transcribe(
        self,
        audio: Any,
        language: Optional[str] = "auto",
        is_partial: bool = False,
        keywords: Optional[list[str]] = None,
    ) -> TranscriptionResult:
        """Transcribe a WAV file path or 16 kHz mono float32 samples in [-1, 1]."""
        if self._model is None:
            self.initialize()

        if audio is None or (hasattr(audio, "__len__") and len(audio) == 0):
            return TranscriptionResult(text="", language="en", is_partial=is_partial)

        lang_arg = normalize_shruti_language(language)
        kw = keywords if keywords is not None else DEFAULT_SHRUTI_KEYWORDS

        try:
            res = self._model.transcribe(audio, language=lang_arg, keywords=kw)
            text = str(res.get("text", "") or "").strip()
            detected_lang = str(res.get("language", "") or lang_arg or "en").strip() or "en"
            return TranscriptionResult(
                text=text,
                language=detected_lang,
                language_probability=1.0,
                is_partial=is_partial,
                pass_ms=float(res.get("ttft_ms", 0.0) or 0.0),
            )
        except Exception as exc:
            raise STTUnavailableError(f"Shruti transcription failed: {exc}") from exc

    def stream_transcribe(
        self,
        chunks: Iterable[Any],
        language: Optional[str] = "auto",
        keywords: Optional[list[str]] = None,
    ) -> Iterator[TranscriptionResult]:
        """Stream 16 kHz mono float chunks (~1s each) through Whistle.stream()."""
        if self._model is None:
            self.initialize()

        lang_arg = normalize_shruti_language(language)
        kw = keywords if keywords is not None else DEFAULT_SHRUTI_KEYWORDS
        committed_parts: list[str] = []

        try:
            for item in self._model.stream(chunks, language=lang_arg, keywords=kw):
                piece = str(item.get("text", "") or "").strip()
                if piece:
                    committed_parts.append(piece)
                pending = str(item.get("pending", "") or "").strip()
                combined = " ".join(committed_parts + ([pending] if pending else [])).strip()
                detected_lang = str(item.get("language", "") or lang_arg or "en").strip() or "en"
                yield TranscriptionResult(
                    text=combined,
                    language=detected_lang,
                    is_partial=bool(pending),
                    pending=pending,
                    pass_ms=float(item.get("pass_ms", 0.0) or 0.0),
                )
        except Exception as exc:
            raise STTUnavailableError(f"Shruti streaming transcription failed: {exc}") from exc


# Backward-compatible alias if any external code imports FasterWhisperSTT
FasterWhisperSTT = ShrutiSTT
