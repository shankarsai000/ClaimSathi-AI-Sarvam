"""Centralized Sarvam AI configuration view derived from app.config.Settings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Optional

from ...config import get_settings

# Application capability gate: ONLY these 5 languages are enabled for users.
SUPPORTED_SARVAM_LANGUAGES = frozenset({"en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"})

# Verified persona IDs from official sarvamai==0.1.52 SDK Literal annotations for bulbul:v4-flash.
# Can be overridden individually via SARVAM_TTS_SPEAKER_<LANG> environment variables.
DEFAULT_VERIFIED_SPEAKERS: Dict[str, str] = {
    "en-IN": "sanchita_en_insurance",
    "hi-IN": "aparna_hi_customer",
    "kn-IN": "chaitra_kn_conversation",
    "te-IN": "kavitha_te_conversation",
    "ta-IN": "gokul_ta_narration",
}

_PLACEHOLDER_SUBSTRINGS = (
    "api_key_here",
    "placeholder",
    "your_sarvam",
    "your_api",
    "changeme",
    "replace_me",
)


def is_valid_api_key(val: Optional[str]) -> bool:
    """Return True iff `val` looks like a real configured Sarvam API key (not blank/placeholder)."""
    if not val:
        return False
    cleaned = val.strip()
    if len(cleaned) < 8:
        return False
    low = cleaned.lower()
    if low.startswith("your_") or low.startswith("sk-your"):
        return False
    if any(tok in low for tok in _PLACEHOLDER_SUBSTRINGS):
        return False
    return True


@dataclass(frozen=True)
class SarvamConfig:
    api_key: Optional[str]
    enabled: bool
    api_base_url: str
    stt_ws_url: str
    stt_model: str
    tts_model: str
    llm_model: str
    conversation_model: str
    speech_sample_rate: int
    timeout_seconds: float
    max_retries: int
    document_ai_enabled: bool
    tts_speakers: Dict[str, str]

    @property
    def is_configured(self) -> bool:
        return self.enabled and is_valid_api_key(self.api_key)

    def resolve_speaker(self, language_code: str, requested_speaker: Optional[str] = None) -> str:
        """Resolve a configured Bulbul v4 Flash speaker persona for `language_code`."""
        if requested_speaker and requested_speaker.strip():
            return requested_speaker.strip()
        lang = (language_code or "en-IN").strip()
        if lang in self.tts_speakers and self.tts_speakers[lang]:
            return self.tts_speakers[lang]
        return self.tts_speakers.get("en-IN") or DEFAULT_VERIFIED_SPEAKERS["en-IN"]


def get_sarvam_config() -> SarvamConfig:
    """Build a fresh SarvamConfig snapshot from backend Settings."""
    s = get_settings()
    raw_secret = s.sarvam_api_key
    key_str: Optional[str] = None
    if raw_secret is not None:
        if hasattr(raw_secret, "get_secret_value"):
            key_str = raw_secret.get_secret_value()
        else:
            key_str = str(raw_secret)
        key_str = key_str.strip() or None

    speakers: Dict[str, str] = {
        "en-IN": (s.sarvam_tts_speaker_en_in or DEFAULT_VERIFIED_SPEAKERS["en-IN"]).strip(),
        "hi-IN": (s.sarvam_tts_speaker_hi_in or DEFAULT_VERIFIED_SPEAKERS["hi-IN"]).strip(),
        "kn-IN": (s.sarvam_tts_speaker_kn_in or DEFAULT_VERIFIED_SPEAKERS["kn-IN"]).strip(),
        "te-IN": (s.sarvam_tts_speaker_te_in or DEFAULT_VERIFIED_SPEAKERS["te-IN"]).strip(),
        "ta-IN": (s.sarvam_tts_speaker_ta_in or DEFAULT_VERIFIED_SPEAKERS["ta-IN"]).strip(),
    }

    return SarvamConfig(
        api_key=key_str,
        enabled=bool(s.sarvam_enabled),
        api_base_url=(s.sarvam_api_base_url or "https://api.sarvam.ai").rstrip("/"),
        stt_ws_url=(s.sarvam_stt_ws_url or "wss://api.sarvam.ai/speech-to-text-realtime/ws").strip(),
        stt_model=(s.sarvam_stt_model or "saaras:v4").strip(),
        tts_model=(s.sarvam_tts_model or "bulbul:v4-flash").strip(),
        llm_model=(s.sarvam_llm_model or "sarvam-105b").strip(),
        conversation_model=(s.sarvam_conversation_model or "sarvam-105b-conversations").strip(),
        speech_sample_rate=int(s.sarvam_speech_sample_rate or 8000),
        timeout_seconds=float(s.sarvam_timeout_seconds or 30.0),
        max_retries=int(s.sarvam_max_retries if s.sarvam_max_retries is not None else 2),
        document_ai_enabled=bool(s.sarvam_document_ai_enabled),
        tts_speakers=speakers,
    )
