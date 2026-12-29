"""Sarvam AI — Single external AI provider integration package for ClaimSathi AI."""

from .client import get_sarvam_client, reset_sarvam_clients
from .config import (
    DEFAULT_VERIFIED_SPEAKERS,
    SUPPORTED_SARVAM_LANGUAGES,
    SarvamConfig,
    get_sarvam_config,
    is_valid_api_key,
)
from .document_ai import SarvamDocumentAI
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
from .llm import SarvamChat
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
from .stt import SarvamRealtimeSession, SarvamSaarasSTT
from .tools import (
    ALLOWLISTED_TOOL_SCHEMAS,
    FORBIDDEN_TOOL_NAMES,
    ToolRejectedError,
    execute_allowlisted_tool,
    get_allowlisted_tool_definitions,
    validate_tool_call,
)
from .tts import SarvamBulbulTTS, split_text_for_tts, strip_speech_tags

__all__ = [
    "ALLOWLISTED_TOOL_SCHEMAS",
    "DEFAULT_VERIFIED_SPEAKERS",
    "DOC_AI_TERMINAL_STATES",
    "DocAIJobStatus",
    "FORBIDDEN_TOOL_NAMES",
    "SUPPORTED_SARVAM_LANGUAGES",
    "SarvamAuthenticationError",
    "SarvamBulbulTTS",
    "SarvamChat",
    "SarvamChatResult",
    "SarvamConfig",
    "SarvamDocAIJobRef",
    "SarvamDocAIResults",
    "SarvamDocAIStatusResponse",
    "SarvamDocumentAI",
    "SarvamError",
    "SarvamInvalidRequestError",
    "SarvamInvalidResponseError",
    "SarvamNotConfiguredError",
    "SarvamRateLimitError",
    "SarvamRealtimeSession",
    "SarvamSaarasSTT",
    "SarvamTTSResult",
    "SarvamToolCall",
    "SarvamTranscriptEvent",
    "SarvamTranscriptionResult",
    "SarvamUnavailableError",
    "ToolRejectedError",
    "execute_allowlisted_tool",
    "get_allowlisted_tool_definitions",
    "get_sarvam_client",
    "get_sarvam_config",
    "is_valid_api_key",
    "map_exception",
    "reset_sarvam_clients",
    "sarvam_health",
    "split_text_for_tts",
    "strip_speech_tags",
    "to_http_exception",
    "validate_tool_call",
]
