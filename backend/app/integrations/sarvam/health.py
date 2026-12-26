"""Non-network health summary for Sarvam AI capabilities."""

from __future__ import annotations

from typing import Any, Dict

from .config import SUPPORTED_SARVAM_LANGUAGES, get_sarvam_config


def sarvam_health() -> Dict[str, Any]:
    """Return configuration status per Sarvam capability without making external API calls."""
    cfg = get_sarvam_config()
    return {
        "provider": "sarvam",
        "enabled": cfg.enabled,
        "configured": cfg.is_configured,
        "languages": sorted(SUPPORTED_SARVAM_LANGUAGES),
        "stt": {"model": cfg.stt_model, "ready": cfg.is_configured},
        "tts": {"model": cfg.tts_model, "ready": cfg.is_configured, "sample_rate_hz": cfg.speech_sample_rate},
        "llm": {
            "model": cfg.llm_model,
            "conversation_model": cfg.conversation_model,
            "ready": cfg.is_configured,
        },
        "document_ai": {
            "enabled": cfg.document_ai_enabled,
            "ready": cfg.is_configured and cfg.document_ai_enabled,
        },
    }
