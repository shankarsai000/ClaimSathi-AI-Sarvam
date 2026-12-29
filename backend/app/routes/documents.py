"""Async Sarvam Document AI extraction endpoints backed by `evidence_jobs`."""

from __future__ import annotations

import json
from typing import Any, Dict, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..auth import get_current_user, get_user_org_id
from ..authorization import authorize_claim_access
from ..database import get_evidence_asset_by_id, get_organisation_processing_mode, log_audit_event
from ..documents.sarvam_extraction import (
    DOCUMENT_TYPES,
    DocumentType,
    build_idempotency_key,
)
from ..integrations.sarvam import SarvamNotConfiguredError, get_sarvam_config, to_http_exception
from ..privacy import IndiaResidencyViolationError, assert_egress_allowed
from ..storage import get_storage_service
from ..workers.queue import enqueue_evidence_job_atomic, get_job_by_idempotency_key

router = APIRouter(prefix="/claims", tags=["Sarvam Document AI"])


class DocumentExtractRequest(BaseModel):
    document_type: DocumentType = Field(default="supporting_document")
    operation: Literal["parse", "extract"] = Field(default="extract")
    language: str = Field(default="en-IN", pattern=r"^(en-IN|hi-IN|kn-IN|te-IN|ta-IN)$")
    consent_confirmed: bool = Field(default=False, description="Explicit claimant consent required before egress.")


@router.post("/{claim_id}/documents/{evidence_id}/extract", status_code=202)
async def enqueue_document_extraction(
    claim_id: str,
    evidence_id: str,
    payload: DocumentExtractRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Queue an asynchronous Sarvam Document AI parse/extract job without blocking FastAPI."""
    await authorize_claim_access(claim_id, current_user)
    if not payload.consent_confirmed:
        raise HTTPException(
            status_code=403,
            detail="Explicit consent_confirmed=true is required before submitting documents to Sarvam Document AI.",
        )

    asset = await get_evidence_asset_by_id(evidence_id)
    if not asset or str(asset.get("claim_id") or "") != claim_id:
        raise HTTPException(status_code=404, detail=f"Evidence '{evidence_id}' not found on claim '{claim_id}'.")

    cfg = get_sarvam_config()
    if not cfg.enabled or not cfg.document_ai_enabled or not cfg.is_configured:
        raise to_http_exception(
            SarvamNotConfiguredError("Sarvam Document AI is not configured or disabled."),
            operation="doc_ai_enqueue",
        )

    org_id = get_user_org_id(current_user)
    proc_mode = await get_organisation_processing_mode(org_id)
    try:
        endpoint = f"{cfg.api_base_url}/doc-ai/v1/job/{payload.operation}"
        assert_egress_allowed(endpoint, processing_mode=proc_mode)
    except IndiaResidencyViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    storage_bucket = str(asset.get("storage_bucket") or "")
    storage_key = str(asset.get("storage_key") or "")
    original_sha256 = str(asset.get("server_sha256") or "")
    if not storage_bucket or not storage_key or not original_sha256:
        raise HTTPException(status_code=409, detail="Evidence asset is missing immutable storage reference.")

    if payload.document_type not in DOCUMENT_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported document_type '{payload.document_type}'.")

    idem_key = build_idempotency_key(original_sha256, payload.document_type, payload.operation)
    job, created_now = await enqueue_evidence_job_atomic(
        organisation_id=org_id,
        claim_id=claim_id,
        evidence_id=evidence_id,
        created_by_user_id=str(current_user.get("sub") or "system"),
        idempotency_key=idem_key,
        payload={
            "job_kind": "sarvam_doc_ai",
            "document_type": payload.document_type,
            "operation": payload.operation,
            "language": payload.language,
            "storage_bucket": storage_bucket,
            "storage_key": storage_key,
            "filename": str(asset.get("original_filename") or f"{evidence_id}.pdf"),
            "content_type": str(asset.get("detected_mime") or "application/pdf"),
            "original_sha256": original_sha256,
            "consent_confirmed": True,
        },
    )

    await log_audit_event(
        user_id=str(current_user.get("sub") or "system"),
        organisation_id=org_id,
        claim_id=claim_id,
        action="SARVAM_DOC_AI_ENQUEUED",
        details=(
            f"Queued Sarvam Document AI {payload.operation} ({payload.document_type}) "
            f"for evidence '{evidence_id}' (job_id={job['job_id']}, dedup={not created_now})."
        ),
        resource_type="evidence",
        resource_id=evidence_id,
        outcome="SUCCESS",
    )

    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "current_stage": job["current_stage"],
        "idempotency_key": idem_key,
        "created_now": created_now,
        "evidence_id": evidence_id,
        "document_type": payload.document_type,
        "operation": payload.operation,
        "provider": "sarvam-doc-ai",
    }


@router.get("/{claim_id}/documents/{evidence_id}/extract")
async def get_document_extraction_status(
    claim_id: str,
    evidence_id: str,
    document_type: DocumentType = "supporting_document",
    operation: Literal["parse", "extract"] = "extract",
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Fetch status and derived Document AI JSON artifact (never replaces original evidence)."""
    await authorize_claim_access(claim_id, current_user)
    asset = await get_evidence_asset_by_id(evidence_id)
    if not asset or str(asset.get("claim_id") or "") != claim_id:
        raise HTTPException(status_code=404, detail=f"Evidence '{evidence_id}' not found on claim '{claim_id}'.")

    original_sha256 = str(asset.get("server_sha256") or "")
    idem_key = build_idempotency_key(original_sha256, document_type, operation)
    job = await get_job_by_idempotency_key(idem_key)
    if not job:
        raise HTTPException(status_code=404, detail="No Document AI extraction job found for this evidence and document type.")

    result_payload: Optional[Dict[str, Any]] = None
    if job["status"] == "succeeded":
        storage = get_storage_service()
        derived_key = storage.build_derived_key(
            get_user_org_id(current_user),
            claim_id,
            "sarvam_doc_ai",
            f"{evidence_id}_{document_type}",
            ext="json",
        )
        try:
            raw = await storage.get_object_bytes(storage.derived_bucket, derived_key)
            result_payload = json.loads(raw.decode("utf-8"))
        except Exception:
            result_payload = None

    return {
        "job_id": job["job_id"],
        "status": job["status"],
        "current_stage": job["current_stage"],
        "last_error": job["last_error"],
        "evidence_id": evidence_id,
        "document_type": document_type,
        "operation": operation,
        "verified": False,
        "result": result_payload,
    }
