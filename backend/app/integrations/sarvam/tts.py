"""Sarvam Bulbul v4 Flash Text-to-Speech adapter with sentence chunking & codec handling."""

from __future__ import annotations

import base64
import io
import logging
import re
import wave
from typing import Any, List, Optional

from ...privacy import RedactionSession
from ...privacy.egress_guard import assert_egress_allowed
from .client import get_sarvam_client
from .config import SUPPORTED_SARVAM_LANGUAGES, SarvamConfig, get_sarvam_config
from .errors import SarvamInvalidRequestError, SarvamInvalidResponseError
from .retry import with_retry
from .schemas import SarvamTTSResult

logger = logging.getLogger("claimsathi.integrations.sarvam.tts")

# Conservative per-request character limit preserving sentence boundaries
MAX_TTS_CHUNK_CHARS = 500
_SUPPORTED_CODECS = frozenset({"wav", "mulaw", "alaw", "linear16", "mp3", "opus", "flac", "aac"})
_TAG_STRIP_RE = re.compile(r"<[^>]{1,40}>")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.?!।॥])\s+")


def strip_speech_tags(text: str) -> str:
    """Remove any angle-bracket markup tags before sending plain text to Bulbul v4 Flash."""
    cleaned = _TAG_STRIP_RE.sub(" ", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def split_text_for_tts(text: str, max_chars: int = MAX_TTS_CHUNK_CHARS) -> List[str]:
    """Split long text on sentence boundaries without exceeding `max_chars` per chunk."""
    cleaned = strip_speech_tags(text)
    if not cleaned:
        return []
    cap = max(60, int(max_chars))
    if len(cleaned) <= cap:
        return [cleaned]

    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cleaned) if s.strip()]
    chunks: List[str] = []
    current = ""
    for sent in sentences:
        if len(sent) > cap:
            if current:
                chunks.append(current)
                current = ""
            # Hard-split oversized sentence on whitespace
            words = sent.split(" ")
            part = ""
            for w in words:
                candidate = f"{part} {w}".strip() if part else w
                if len(candidate) <= cap:
                    part = candidate
                else:
                    if part:
                        chunks.append(part)
                    while len(w) > cap:
                        chunks.append(w[:cap])
                        w = w[cap:]
                    part = w
            if part:
                current = part
            continue
        candidate = f"{current} {sent}".strip() if current else sent
        if len(candidate) <= cap:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = sent
    if current:
        chunks.append(current)
    return chunks


def _concat_wav_chunks(chunks: List[bytes]) -> bytes:
    """Concatenate multiple RIFF/WAV byte chunks cleanly into one WAV container."""
    if len(chunks) == 1:
        return chunks[0]
    params = None
    frames: List[bytes] = []
    for raw in chunks:
        if raw[:4] != b"RIFF":
            return b"".join(chunks)
        with wave.open(io.BytesIO(raw), "rb") as wf:
            p = wf.getparams()
            if params is None:
                params = p
            frames.append(wf.readframes(wf.getnframes()))
    if params is None:
        return b""
    out = io.BytesIO()
    with wave.open(out, "wb") as wf_out:
        wf_out.setnchannels(params.nchannels)
        wf_out.setsampwidth(params.sampwidth)
        wf_out.setframerate(params.framerate)
        for f in frames:
            wf_out.writeframes(f)
    return out.getvalue()


class SarvamBulbulTTS:
    """Production TTS adapter backed exclusively by Sarvam AI `bulbul:v4-flash`."""

    def __init__(self, *, client: Any = None, config: Optional[SarvamConfig] = None) -> None:
        self._injected_client = client
        self._config = config

    def _cfg(self) -> SarvamConfig:
        return self._config or get_sarvam_config()

    def _client(self, *, processing_mode: Optional[str] = None) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        return get_sarvam_client(processing_mode=processing_mode, config=self._cfg())

    def resolve_speaker(self, language_code: Optional[str] = None, requested_speaker: Optional[str] = None) -> str:
        lang = (language_code or "en-IN").strip()
        if lang not in SUPPORTED_SARVAM_LANGUAGES:
            lang = "en-IN"
        return self._cfg().resolve_speaker(lang, requested_speaker)

    async def synthesize(
        self,
        text: str,
        *,
        language_code: Optional[str] = None,
        speaker: Optional[str] = None,
        sample_rate_hz: Optional[int] = None,
        output_audio_codec: str = "wav",
        pace: float = 1.0,
        processing_mode: Optional[str] = None,
        redact_pii: bool = False,
    ) -> SarvamTTSResult:
        """Synthesize plain text via Sarvam Bulbul v4 Flash REST API.

        `redact_pii` defaults to False because TTS speaks assistant replies/read-back
        confirmations directly back to the claimant (replacing values with `[POLICY_1]`
        placeholders would break read-back confirmation). Callers synthesizing untrusted
        third-party text may opt in with `redact_pii=True`.
        """
        cfg = self._cfg()
        clean_text = strip_speech_tags(text)
        if not clean_text:
            raise SarvamInvalidRequestError("Text to synthesize cannot be empty.", code="empty_tts_text")

        if redact_pii:
            clean_text = RedactionSession().redact_text(clean_text).redacted_text

        lang = (language_code or "hi-IN").strip()
        if lang not in SUPPORTED_SARVAM_LANGUAGES:
            lang = "en-IN"
        eff_speaker = self.resolve_speaker(lang, speaker)
        codec = (output_audio_codec or "wav").strip().lower()
        if codec not in _SUPPORTED_CODECS:
            raise SarvamInvalidRequestError(f"Unsupported TTS output codec '{codec}'.", code="invalid_audio_codec")

        eff_rate = int(sample_rate_hz or cfg.speech_sample_rate)
        eff_pace = max(0.5, min(2.0, float(pace)))
        chunks = split_text_for_tts(clean_text)
        if not chunks:
            raise SarvamInvalidRequestError("Text to synthesize cannot be empty.", code="empty_tts_text")

        assert_egress_allowed(f"{cfg.api_base_url}/text-to-speech", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        decoded_chunks: List[bytes] = []
        last_req_id: Optional[str] = None

        for chunk in chunks:
            async def _call(c: str = chunk) -> Any:
                return await client.text_to_speech.convert(
                    text=c,
                    language_code=lang,
                    speaker=eff_speaker,
                    model=cfg.tts_model,
                    speech_sample_rate=eff_rate,
                    output_audio_codec=codec,
                    pace=eff_pace,
                    enable_preprocessing=True,
                )

            resp = await with_retry("tts_convert", _call, max_retries=cfg.max_retries)
            audios = getattr(resp, "audios", None) or []
            if not audios:
                raise SarvamInvalidResponseError("Sarvam TTS returned empty audio list.")
            raw_b64 = "".join(str(a) for a in audios if a)
            if not raw_b64:
                raise SarvamInvalidResponseError("Sarvam TTS returned blank base64 audio.")
            try:
                audio_part = base64.b64decode(raw_b64, validate=False)
            except Exception as exc:
                raise SarvamInvalidResponseError(f"Sarvam TTS returned invalid base64 audio ({type(exc).__name__}).") from None
            if not audio_part:
                raise SarvamInvalidResponseError("Sarvam TTS decoded to empty audio bytes.")
            decoded_chunks.append(audio_part)
            rid = getattr(resp, "request_id", None)
            if rid:
                last_req_id = str(rid)

        combined = _concat_wav_chunks(decoded_chunks) if codec == "wav" else b"".join(decoded_chunks)
        return SarvamTTSResult(
            audio_bytes=combined,
            codec=codec,
            sample_rate_hz=eff_rate,
            speaker=eff_speaker,
            language_code=lang,
            model=cfg.tts_model,
            request_id=last_req_id,
            chunk_count=len(decoded_chunks),
        )
