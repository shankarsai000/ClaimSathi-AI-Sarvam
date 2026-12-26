"""Sarvam Saaras v4 Speech-to-Text adapter (REST batch + Realtime Streaming WS)."""

from __future__ import annotations

import base64
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

from sarvamai.types.realtime_audio_input import RealtimeAudioInput
from sarvamai.types.realtime_end import RealtimeEnd
from sarvamai.types.realtime_flush import RealtimeFlush
from sarvamai.types.realtime_config_updated import RealtimeConfigUpdated
from sarvamai.types.realtime_error import RealtimeError
from sarvamai.types.realtime_pong import RealtimePong
from sarvamai.types.realtime_session_begin import RealtimeSessionBegin
from sarvamai.types.realtime_session_end import RealtimeSessionEnd
from sarvamai.types.realtime_transcript_final import RealtimeTranscriptFinal
from sarvamai.types.realtime_transcript_partial import RealtimeTranscriptPartial
from sarvamai.types.realtime_vad_speech_end import RealtimeVadSpeechEnd
from sarvamai.types.realtime_vad_speech_start import RealtimeVadSpeechStart

from ...privacy.egress_guard import assert_egress_allowed
from .client import get_sarvam_client
from .config import SUPPORTED_SARVAM_LANGUAGES, SarvamConfig, get_sarvam_config
from .errors import (
    SarvamInvalidRequestError,
    SarvamInvalidResponseError,
    SarvamNotConfiguredError,
    map_exception,
)
from .retry import with_retry
from .schemas import SarvamTranscriptEvent, SarvamTranscriptionResult

logger = logging.getLogger("claimsathi.integrations.sarvam.stt")

_CODEC_MAP: Dict[str, str] = {
    "mulaw": "mulaw",
    "alaw": "alaw",
    "pcm16": "linear16",
    "linear16": "linear16",
}

_MIME_TO_REST_CODEC: Dict[str, str] = {
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/wave": "wav",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/ogg": "ogg",
    "audio/opus": "opus",
    "audio/flac": "flac",
    "audio/aac": "aac",
    "audio/mp4": "mp4",
    "audio/x-m4a": "x-m4a",
}


def _normalize_rest_language(language_code: Optional[str]) -> str:
    raw = (language_code or "").strip()
    if not raw or raw.lower() in ("indic-auto", "auto", "unknown"):
        return "unknown"
    if raw in SUPPORTED_SARVAM_LANGUAGES:
        return raw
    return "unknown"


def _normalize_ws_language(language_code: Optional[str]) -> str:
    raw = (language_code or "").strip()
    if not raw or raw.lower() in ("indic-auto", "auto", "unknown"):
        return "auto"
    if raw in SUPPORTED_SARVAM_LANGUAGES:
        return raw
    return "auto"


def _map_ws_event(raw: Any) -> Optional[SarvamTranscriptEvent]:
    if isinstance(raw, RealtimeSessionBegin):
        return SarvamTranscriptEvent(event_type="session_begin")
    if isinstance(raw, RealtimeVadSpeechStart):
        return SarvamTranscriptEvent(event_type="vad_speech_start")
    if isinstance(raw, RealtimeVadSpeechEnd):
        return SarvamTranscriptEvent(event_type="vad_speech_end")
    if isinstance(raw, RealtimeTranscriptPartial):
        return SarvamTranscriptEvent(
            event_type="partial",
            text=str(getattr(raw, "text", "") or ""),
            language=getattr(raw, "language", None),
            utterance_idx=getattr(raw, "utterance_idx", None),
        )
    if isinstance(raw, RealtimeTranscriptFinal):
        return SarvamTranscriptEvent(
            event_type="final",
            text=str(getattr(raw, "text", "") or ""),
            language=getattr(raw, "language", None),
            language_confidence=getattr(raw, "language_confidence", None),
            utterance_idx=getattr(raw, "utterance_idx", None),
            start_s=getattr(raw, "start_s", None),
            end_s=getattr(raw, "end_s", None),
        )
    if isinstance(raw, RealtimeConfigUpdated):
        return SarvamTranscriptEvent(event_type="config_updated")
    if isinstance(raw, RealtimePong):
        return SarvamTranscriptEvent(event_type="pong")
    if isinstance(raw, RealtimeSessionEnd):
        return SarvamTranscriptEvent(event_type="session_end")
    if isinstance(raw, RealtimeError):
        return SarvamTranscriptEvent(
            event_type="error",
            error_code=str(getattr(raw, "code", "") or ""),
            error_message=str(getattr(raw, "message", "") or "Sarvam streaming STT error"),
            is_fatal=bool(getattr(raw, "is_fatal", False)),
        )
    return None


class SarvamRealtimeSession:
    """Thin wrapper over Sarvam's AsyncSpeechToTextRealtimeStreamingSocketClient."""

    def __init__(self, socket: Any) -> None:
        self._socket = socket

    async def send_audio(self, audio_bytes: bytes) -> None:
        if not audio_bytes:
            return
        b64 = base64.b64encode(audio_bytes).decode("ascii")
        await self._socket.send_realtime_audio_input(RealtimeAudioInput(audio=b64))

    async def flush(self) -> None:
        await self._socket.send_realtime_flush(RealtimeFlush())

    async def end(self) -> None:
        await self._socket.send_realtime_end(RealtimeEnd())

    async def recv_event(self) -> Optional[SarvamTranscriptEvent]:
        raw = await self._socket.recv()
        return _map_ws_event(raw)

    async def iter_events(self) -> AsyncIterator[SarvamTranscriptEvent]:
        while True:
            ev = await self.recv_event()
            if ev is None:
                continue
            yield ev
            if ev.event_type == "session_end":
                break


class SarvamSaarasSTT:
    """Production STT adapter backed exclusively by Sarvam AI `saaras:v4`."""

    def __init__(self, *, client: Any = None, config: Optional[SarvamConfig] = None) -> None:
        self._injected_client = client
        self._config = config

    def _cfg(self) -> SarvamConfig:
        return self._config or get_sarvam_config()

    def _client(self, *, processing_mode: Optional[str] = None) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        return get_sarvam_client(processing_mode=processing_mode, config=self._cfg())

    async def transcribe(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "recording.wav",
        content_type: str = "audio/wav",
        language_code: Optional[str] = None,
        mode: str = "codemix",
        keyterms: Optional[List[str]] = None,
        processing_mode: Optional[str] = None,
    ) -> SarvamTranscriptionResult:
        """Transcribe uploaded audio via Sarvam Saaras v4 REST API."""
        if not audio_bytes:
            raise SarvamInvalidRequestError("Cannot transcribe empty audio payload.", code="empty_audio")

        cfg = self._cfg()
        assert_egress_allowed(f"{cfg.api_base_url}/speech-to-text", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        target_lang = _normalize_rest_language(language_code)
        codec = _MIME_TO_REST_CODEC.get((content_type or "").lower().split(";")[0].strip())
        safe_mode = mode if mode in ("transcribe", "translate", "verbatim", "translit", "codemix") else "codemix"

        async def _call() -> Any:
            kwargs: Dict[str, Any] = {
                "file": (filename, audio_bytes, content_type or "audio/wav"),
                "model": cfg.stt_model,
                "mode": safe_mode,
                "language_code": target_lang,
            }
            if codec:
                kwargs["input_audio_codec"] = codec
            if keyterms:
                kwargs["keyterms"] = list(keyterms)[:100]
            return await client.speech_to_text.transcribe(**kwargs)

        resp = await with_retry("stt_transcribe", _call, max_retries=cfg.max_retries)
        transcript = str(getattr(resp, "transcript", "") or "").strip()
        det_lang = getattr(resp, "language_code", None)
        lang_prob = getattr(resp, "language_probability", None)
        req_id = getattr(resp, "request_id", None)
        return SarvamTranscriptionResult(
            transcript=transcript,
            model=cfg.stt_model,
            detected_language=str(det_lang) if det_lang else (None if target_lang == "unknown" else target_lang),
            language_probability=float(lang_prob) if isinstance(lang_prob, (int, float)) else None,
            request_id=str(req_id) if req_id else None,
            mode=safe_mode,
        )

    @asynccontextmanager
    async def stream_session(
        self,
        *,
        language_code: Optional[str] = None,
        codec: str = "mulaw",
        sample_rate_hz: Optional[int] = None,
        mode: str = "codemix",
        keyterms: Optional[List[str]] = None,
        endpointing: str = "vad",
        processing_mode: Optional[str] = None,
    ) -> AsyncIterator[SarvamRealtimeSession]:
        """Open a Sarvam Saaras v4 Realtime Streaming WebSocket session.

        Supports native 8 kHz G.711 `mulaw`, `alaw`, and `linear16` telephony frames.
        """
        cfg = self._cfg()
        if not cfg.enabled:
            raise SarvamNotConfiguredError("Sarvam AI integration is disabled.", code="ai_provider_disabled")
        assert_egress_allowed(cfg.stt_ws_url, processing_mode=processing_mode)

        client = self._client(processing_mode=processing_mode)
        ws_lang = _normalize_ws_language(language_code)
        ws_enc = _CODEC_MAP.get((codec or "mulaw").strip().lower(), "mulaw")
        ws_rate = str(int(sample_rate_hz or cfg.speech_sample_rate))
        safe_mode = mode if mode in ("transcribe", "translate", "verbatim", "translit", "codemix") else "codemix"
        keyterms_str = ",".join(t.strip() for t in (keyterms or [])[:100] if t and t.strip()) or None

        try:
            async with client.speech_to_text_realtime_streaming.connect(
                language_code=ws_lang,
                model=cfg.stt_model,
                mode=safe_mode,
                encoding=ws_enc,
                sample_rate=ws_rate,
                endpointing=endpointing if endpointing in ("vad", "manual") else "vad",
                keyterms=keyterms_str,
            ) as ws:
                yield SarvamRealtimeSession(ws)
        except Exception as exc:
            raise map_exception(exc, operation="stt_realtime_stream") from None
