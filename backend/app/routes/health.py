from fastapi import APIRouter
from ..config import get_settings
from ..integrations.sarvam import get_sarvam_config, sarvam_health
from ..models import HealthResponse

router = APIRouter(tags=["Health"])


@router.get("/health", response_model=HealthResponse)
async def health_check():
    settings = get_settings()
    cfg = get_sarvam_config()
    cap_health = sarvam_health()
    return HealthResponse(
        status="healthy",
        version="0.2.0-phase2",
        environment=settings.app_env,
        sarvam_configured=cfg.is_configured,
        sarvam_stt_model=cfg.stt_model,
        sarvam_tts_model=cfg.tts_model,
        sarvam_llm_model=cfg.llm_model,
        sarvam_document_ai_enabled=cfg.document_ai_enabled,
        ai_provider="sarvam",
        capabilities=cap_health,
        is_demo=not cfg.is_configured,
    )
