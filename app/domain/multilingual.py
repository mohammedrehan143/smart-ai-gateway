"""Multilingual language registry, script detection, and agent/model prompt instructions."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Dict, Optional


@dataclass(frozen=True)
class LanguageProfile:
    """Metadata for a supported gateway language."""

    code: str
    name: str
    native_name: str
    bcp47: str
    instruction_hint: str


SUPPORTED_LANGUAGES: Dict[str, LanguageProfile] = {
    "en": LanguageProfile(
        code="en",
        name="English",
        native_name="English",
        bcp47="en-IN",
        instruction_hint="Respond clearly in English.",
    ),
    "hi": LanguageProfile(
        code="hi",
        name="Hindi",
        native_name="हिन्दी",
        bcp47="hi-IN",
        instruction_hint=(
            "Respond naturally in Hindi (Devanagari script, or Hinglish if the user wrote in Hinglish). "
            "Preserve all technical terminology, code blocks, API names, CLI flags, and programming syntax in English."
        ),
    ),
    "kn": LanguageProfile(
        code="kn",
        name="Kannada",
        native_name="ಕನ್ನಡ",
        bcp47="kn-IN",
        instruction_hint=(
            "Respond naturally in Kannada (Kannada script, or Kanglish if the user wrote in Kannada-English). "
            "Preserve all technical terminology, code blocks, API names, CLI flags, and programming syntax in English."
        ),
    ),
}

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_KANNADA_RE = re.compile(r"[\u0C80-\u0CFF]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_HINGLISH_MARKERS = re.compile(
    r"\b(kya|kaise|hai|hain|mera|meri|karo|batao|samjhao|chahiye|nahi|aur|mein|liye|hindi)\b",
    re.IGNORECASE,
)
_KANGLISH_MARKERS = re.compile(
    r"\b(hegide|hege|illa|madi|helu|kannada|nanna|yakke|yenu|beku|hogona|gottilla)\b",
    re.IGNORECASE,
)


def register_language(profile: LanguageProfile) -> None:
    """Registers an additional language profile dynamically (extensible for more Indian languages)."""
    SUPPORTED_LANGUAGES[profile.code.lower()] = profile


def normalize_language_code(code: Optional[str]) -> Optional[str]:
    """Normalizes language code or name to a supported ISO code, or None if unset."""
    if not code:
        return None
    cleaned = str(code).strip().lower()
    aliases = {
        "english": "en",
        "en-us": "en",
        "en-in": "en",
        "hindi": "hi",
        "hi-in": "hi",
        "hinglish": "hi",
        "kannada": "kn",
        "kn-in": "kn",
        "kanglish": "kn",
    }
    mapped = aliases.get(cleaned, cleaned)
    return mapped if mapped in SUPPORTED_LANGUAGES else None


def detect_language_from_text(text: str) -> str:
    """Detects primary or mixed language (en, hi, kn) from prompt text without external translation calls."""
    if not text:
        return "en"
    if _KANNADA_RE.search(text):
        return "kn"
    if _DEVANAGARI_RE.search(text):
        return "hi"
    if _KANGLISH_MARKERS.search(text):
        return "kn"
    if _HINGLISH_MARKERS.search(text):
        return "hi"
    return "en"


def is_mixed_language(text: str) -> bool:
    """Returns True if text mixes Indian script/markers with Latin technical/conversational tokens."""
    if not text:
        return False
    has_latin = bool(_LATIN_RE.search(text))
    has_indic_script = bool(_DEVANAGARI_RE.search(text) or _KANNADA_RE.search(text))
    if has_latin and has_indic_script:
        return True
    return bool(_HINGLISH_MARKERS.search(text) or _KANGLISH_MARKERS.search(text))


def build_multilingual_instruction(
    requested_language: Optional[str],
    prompt_text: str = "",
) -> Optional[str]:
    """Builds a concise, non-intrusive system instruction for multilingual AI & orchestration responses.

    Avoids unnecessary translation when the prompt is already in English and no non-English language is selected.
    """
    lang = normalize_language_code(requested_language) or detect_language_from_text(prompt_text)
    if lang == "en" and not requested_language:
        return None
    profile = SUPPORTED_LANGUAGES.get(lang)
    if not profile:
        return None
    if lang == "en":
        return None

    mixed_note = (
        " The user may use mixed-language phrasing (e.g., Hinglish or Kannada-English); understand it directly without requiring translation."
        if is_mixed_language(prompt_text)
        else ""
    )
    return f"[Multilingual Policy: {profile.name} ({profile.code})] {profile.instruction_hint}{mixed_note}"
