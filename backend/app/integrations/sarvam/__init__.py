"""Sarvam AI core integration package (Day 1 foundation: config, client, errors, retry, schemas, health)."""

from .client import get_sarvam_client, reset_sarvam_clients
from .config import (
    DEFAULT_VERIFIED_SPEAKERS,
    SUPPORTED_SARVAM_LANGUAGES,
    SarvamConfig,
    get_sarvam_config,
    is_valid_api_key,
)
from .errors import (
    SarvamAuthenticationError,
    SarvamError,
    SarvamInvalidRequestError,
    SarvamInvalidResponseError,
    SarvamNotConfiguredError,
    SarvamRateLimitError,
    SarvamUnavailableError,
    map_exception,
    to_http_exception,
)
from .health import sarvam_health
from .retry import is_retryable, with_retry
from .schemas import (
    DOC_AI_TERMINAL_STATES,
    DocAIJobStatus,
    SarvamChatResult,
    SarvamDocAIJobRef,
    SarvamDocAIResults,
    SarvamDocAIStatusResponse,
    SarvamTTSResult,
    SarvamToolCall,
    SarvamTranscriptEvent,
    SarvamTranscriptionResult,
)

__all__ = [
    "DEFAULT_VERIFIED_SPEAKERS",
    "DOC_AI_TERMINAL_STATES",
    "DocAIJobStatus",
    "SUPPORTED_SARVAM_LANGUAGES",
    "SarvamAuthenticationError",
    "SarvamChatResult",
    "SarvamConfig",
    "SarvamDocAIJobRef",
    "SarvamDocAIResults",
    "SarvamDocAIStatusResponse",
    "SarvamError",
    "SarvamInvalidRequestError",
    "SarvamInvalidResponseError",
    "SarvamNotConfiguredError",
    "SarvamRateLimitError",
    "SarvamTTSResult",
    "SarvamToolCall",
    "SarvamTranscriptEvent",
    "SarvamTranscriptionResult",
    "SarvamUnavailableError",
    "get_sarvam_client",
    "get_sarvam_config",
    "is_retryable",
    "is_valid_api_key",
    "map_exception",
    "reset_sarvam_clients",
    "sarvam_health",
    "to_http_exception",
    "with_retry",
]
