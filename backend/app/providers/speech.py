"""
Speech synthesis providers for ClaimSathi AI.
Backed exclusively by Sarvam AI Bulbul v4 Flash TTS (`bulbul:v4-flash`).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import logging
from typing import Optional

import httpx

from ..audio_utils import generate_demo_wav
from ..config import get_settings
from ..integrations.sarvam import (
    SarvamBulbulTTS,
    get_sarvam_config,
    strip_speech_tags,
    to_http_exception,
)
from ..privacy import IndiaResidencyViolationError

logger = logging.getLogger("claimsathi.speech")


def strip_audio_tags(text: str) -> str:
    """Remove all inline angle-bracket markup tags for clean plain-text UI and Bulbul v4 Flash TTS."""
    return strip_speech_tags(text)


class SpeechProvider(ABC):
    """Abstract interface for text-to-speech providers."""

    @abstractmethod
    async def synthesize(
        self,
        text: str,
        language: Optional[str] = None,
        voice: Optional[str] = None,
        speed: float = 1.0,
        processing_mode: Optional[str] = None,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
        output_audio_codec: str = "wav",
        sample_rate_hz: Optional[int] = None,
    ) -> bytes:
        """Convert text into audio bytes."""
        ...

    @abstractmethod
    def get_provider_name(self) -> str:
        ...


class SarvamSpeechProvider(SpeechProvider):
    """Live integration with Sarvam AI Bulbul v4 Flash Text-to-Speech API."""

    def __init__(self, *, client: Optional[object] = None) -> None:
        self._adapter = SarvamBulbulTTS(client=client)

    def get_provider_name(self) -> str:
        cfg = get_sarvam_config()
        return f"Sarvam Bulbul ({cfg.tts_model}) [LIVE]"

    def resolve_effective_voice(
        self,
        requested_voice: Optional[str] = None,
        language: Optional[str] = None,
    ) -> str:
        """Resolve a verified Bulbul v4 Flash speaker persona for the requested language."""
        return self._adapter.resolve_speaker(language_code=language, requested_speaker=requested_voice)

    async def synthesize(
        self,
        text: str,
        language: Optional[str] = None,
        voice: Optional[str] = None,
        speed: float = 1.0,
        processing_mode: Optional[str] = None,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
        output_audio_codec: str = "wav",
        sample_rate_hz: Optional[int] = None,
    ) -> bytes:
        del http_transport  # ResidencyTransport is bound inside get_sarvam_client
        try:
            result = await self._adapter.synthesize(
                text=text,
                language_code=language,
                speaker=voice,
                sample_rate_hz=sample_rate_hz,
                output_audio_codec=output_audio_codec,
                pace=speed,
                processing_mode=processing_mode,
            )
            return result.audio_bytes
        except IndiaResidencyViolationError:
            raise
        except Exception as exc:
            logger.warning("Sarvam Bulbul TTS failed (%s).", type(exc).__name__)
            raise to_http_exception(exc, operation="tts_synthesize") from None


class MockSpeechProvider(SpeechProvider):
    """Test/demo-only simulated TTS provider (never used in production fallback)."""

    async def synthesize(
        self,
        text: str,
        language: Optional[str] = None,
        voice: Optional[str] = None,
        speed: float = 1.0,
        processing_mode: Optional[str] = None,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
        output_audio_codec: str = "wav",
        sample_rate_hz: Optional[int] = None,
    ) -> bytes:
        return generate_demo_wav(duration_seconds=1.5, frequency=440.0)

    def get_provider_name(self) -> str:
        return "MockSpeech [DEMO]"


def get_speech_provider(*, demo: bool = False) -> SpeechProvider:
    """Factory returning SarvamSpeechProvider (or MockSpeechProvider only in dev/test demo mode)."""
    settings = get_settings()
    if demo and settings.is_development_or_test:
        return MockSpeechProvider()
    return SarvamSpeechProvider()
