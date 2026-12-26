"""Typed request/response schemas for Sarvam AI adapters."""

from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class SarvamTranscriptEvent(BaseModel):
    """Mapped event from Sarvam Saaras v4 realtime streaming STT."""

    event_type: Literal[
        "session_begin",
        "vad_speech_start",
        "vad_speech_end",
        "partial",
        "final",
        "config_updated",
        "pong",
        "session_end",
        "error",
    ]
    text: str = ""
    language: Optional[str] = None
    language_confidence: Optional[float] = None
    utterance_idx: Optional[int] = None
    start_s: Optional[float] = None
    end_s: Optional[float] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    is_fatal: bool = False


class SarvamTranscriptionResult(BaseModel):
    """Normalized batch transcription result from Sarvam Saaras v4."""

    transcript: str
    model: str
    detected_language: Optional[str] = None
    language_probability: Optional[float] = None
    request_id: Optional[str] = None
    mode: str = "transcribe"
    provider: str = "sarvam"


class SarvamTTSResult(BaseModel):
    """Normalized synthesis result from Sarvam Bulbul v4 Flash."""

    audio_bytes: bytes
    codec: str
    sample_rate_hz: int
    speaker: str
    language_code: str
    model: str
    request_id: Optional[str] = None
    chunk_count: int = 1


class SarvamToolCall(BaseModel):
    """Proposed tool call returned by Sarvam 105B (never executed automatically)."""

    id: str
    name: str
    arguments: Dict[str, Any] = Field(default_factory=dict)


class SarvamChatResult(BaseModel):
    """Normalized response from Sarvam 105B Chat Completions V2."""

    content: str = ""
    model: str
    parsed_json: Optional[Dict[str, Any]] = None
    tool_calls: List[SarvamToolCall] = Field(default_factory=list)
    finish_reason: Optional[str] = None
    usage_total_tokens: Optional[int] = None
    provider: str = "sarvam"


class DocAIJobStatus(str, Enum):
    """Recognized Sarvam Document AI lifecycle states."""

    ACCEPTED = "accepted"
    PENDING = "pending"
    RUNNING = "running"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"
    REJECTED = "rejected"


DOC_AI_TERMINAL_STATES = frozenset(
    {
        DocAIJobStatus.COMPLETED.value,
        DocAIJobStatus.PARTIALLY_COMPLETED.value,
        DocAIJobStatus.FAILED.value,
        DocAIJobStatus.REJECTED.value,
    }
)


class SarvamDocAIJobRef(BaseModel):
    """Handle returned when a Sarvam Document AI parse or extract job is submitted."""

    job_id: str
    status: str
    operation: Literal["parse", "extract"]
    run_id: Optional[str] = None
    idempotency_key: Optional[str] = None


class SarvamDocAIStatusResponse(BaseModel):
    """Normalized job status snapshot from Sarvam Document AI."""

    job_id: str
    status: str
    is_terminal: bool
    phase: Optional[str] = None
    progress: Optional[Any] = None
    results_url: Optional[str] = None
    error_message: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None


class SarvamDocAIResults(BaseModel):
    """Derived Document AI extraction output with provenance metadata."""

    job_id: str
    status: str
    result_type: Optional[str] = None
    extracted: Dict[str, Any] = Field(default_factory=dict)
    source_map: Optional[Any] = None
    annotations: Optional[Any] = None
    download_url: Optional[str] = None
    verified: bool = False  # AI-derived output is NEVER automatically verified evidence
