"""Core domain & health schemas for ClaimSathi AI (Day 1 foundation)."""

from __future__ import annotations

from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


class ClaimStatus(str, Enum):
    DRAFT = "draft"
    INTAKE_IN_PROGRESS = "intake_in_progress"
    INTAKE_CONFIRMED = "intake_confirmed"
    EVIDENCE_PENDING = "evidence_pending"
    VERIFICATION_IN_PROGRESS = "verification_in_progress"
    DOSSIER_READY = "dossier_ready"
    QUEUED_FOR_SUBMISSION = "queued_for_submission"
    SUBMITTED_TO_INSURER = "submitted_to_insurer"
    ACKNOWLEDGED_BY_INSURER = "acknowledged_by_insurer"
    UNDER_SURVEYOR_REVIEW = "under_surveyor_review"
    APPROVED_FOR_SETTLEMENT = "approved_for_settlement"
    REQUIRES_ACTION = "requires_action"
    CLOSED_DECLINED_HUMAN = "closed_declined_human"
    WITHDRAWN = "withdrawn"


class FieldConfidence(str, Enum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    MISSING = "missing"


class ClaimField(BaseModel):
    name: str
    label: str
    value: Optional[str] = None
    confidence: FieldConfidence = FieldConfidence.MISSING


class HealthResponse(BaseModel):
    status: str
    version: str
    environment: str
    sarvam_configured: bool = False
    sarvam_stt_model: str = ""
    sarvam_tts_model: str = ""
    sarvam_llm_model: str = ""
    sarvam_document_ai_enabled: bool = False
    ai_provider: str = "sarvam"
    capabilities: dict[str, Any] = Field(default_factory=dict)
    is_demo: bool = True
