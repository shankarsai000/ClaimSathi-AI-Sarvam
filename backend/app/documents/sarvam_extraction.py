"""Per-document extraction schemas & async job processor for Sarvam Document AI.

Preservation guarantees:
- Original uploaded documents, SHA-256 hashes, WORM S3 objects, timestamps, ownership,
  and chain-of-custody ledger records are NEVER modified or replaced.
- All outputs are stored as derived artifacts (`verified=False`) linked to the original `evidence_id`.
- Partial completions or low-confidence extractions automatically set `requires_reviewer_review=True`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from ..database import get_organisation_processing_mode, log_audit_event
from ..integrations.sarvam import (
    DOC_AI_TERMINAL_STATES,
    SarvamDocumentAI,
    SarvamError,
    get_sarvam_config,
)
from ..ledger import append_ledger_event
from ..observability import observe_stage_latency, record_cost_entry, record_provider_failure
from ..privacy import IndiaResidencyViolationError
from ..storage import get_storage_service

logger = logging.getLogger("claimsathi.documents.sarvam_extraction")

DocumentType = Literal[
    "insurance_policy",
    "vehicle_rc",
    "driving_licence",
    "repair_estimate",
    "garage_invoice",
    "fir_document",
    "survey_report",
    "supporting_document",
]

DOCUMENT_TYPES: Dict[str, List[str]] = {
    "insurance_policy": [
        "policy_number",
        "insurer_name",
        "policyholder_name",
        "vehicle_registration",
        "policy_start_date",
        "policy_end_date",
        "idv_inr",
        "zero_depreciation",
    ],
    "vehicle_rc": [
        "registration_number",
        "owner_name",
        "vehicle_make_model",
        "vehicle_class",
        "fuel_type",
        "chassis_number",
        "engine_number",
        "registration_date",
    ],
    "driving_licence": [
        "licence_number",
        "holder_name",
        "date_of_birth",
        "valid_from",
        "valid_until",
        "issuing_authority",
        "vehicle_classes",
    ],
    "repair_estimate": [
        "garage_name",
        "estimate_number",
        "estimate_date",
        "vehicle_registration",
        "total_parts_inr",
        "total_labour_inr",
        "tax_inr",
        "grand_total_inr",
    ],
    "garage_invoice": [
        "garage_name",
        "gstin",
        "invoice_number",
        "invoice_date",
        "vehicle_registration",
        "taxable_amount_inr",
        "gst_amount_inr",
        "total_amount_inr",
    ],
    "fir_document": [
        "fir_number",
        "police_station",
        "district",
        "registration_date",
        "incident_date",
        "incident_location",
        "vehicle_registration",
        "sections_cited",
    ],
    "survey_report": [
        "surveyor_name",
        "report_number",
        "survey_date",
        "vehicle_registration",
        "assessed_amount_inr",
        "cause_of_loss",
        "recommendations",
    ],
    "supporting_document": [
        "document_title",
        "document_date",
        "reference_number",
        "summary_text",
        "vehicle_registration",
    ],
}

LOW_CONFIDENCE_THRESHOLD = 0.70


class ExtractedField(BaseModel):
    """Single extracted field with provenance and confidence — never auto-verified."""

    field_name: str
    value: Optional[Any] = None
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    source_location: Optional[str] = None
    extracted_vs_inferred: Literal["extracted", "inferred"] = "extracted"
    verified: bool = False


class DocumentExtractionResult(BaseModel):
    """Derived Document AI artifact stored separately from original WORM evidence."""

    evidence_id: str
    claim_id: Optional[str] = None
    original_sha256: str
    document_type: DocumentType
    operation: Literal["parse", "extract"]
    sarvam_job_id: str
    sarvam_status: str
    provider: str = "sarvam-doc-ai"
    fields: List[ExtractedField] = Field(default_factory=list)
    raw_parsed_summary: Optional[Dict[str, Any]] = None
    source_map: Optional[Any] = None
    verified: bool = False  # Derived AI interpretation is never verified evidence
    requires_reviewer_review: bool = False
    review_reasons: List[str] = Field(default_factory=list)
    derived_artifact_bucket: Optional[str] = None
    derived_artifact_key: Optional[str] = None
    processed_at: str


def build_idempotency_key(original_sha256: str, document_type: str, operation: str = "extract") -> str:
    """Deterministic idempotency key preventing duplicate Sarvam Document AI submissions."""
    raw = f"sarvam_doc_ai:{operation}:{document_type}:{original_sha256.lower().strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


def build_sarvam_json_schema(document_type: DocumentType) -> Dict[str, Any]:
    """Build JSON Schema matching the expected fields for `document_type`."""
    field_names = DOCUMENT_TYPES.get(document_type, DOCUMENT_TYPES["supporting_document"])
    properties: Dict[str, Any] = {}
    for fname in field_names:
        properties[fname] = {
            "type": ["string", "number", "boolean", "null"],
            "description": f"Extracted {fname.replace('_', ' ')} from {document_type.replace('_', ' ')}. Leave null if absent.",
        }
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }


def _extract_confidence(field_name: str, annotations: Any) -> Optional[float]:
    if not isinstance(annotations, dict):
        return None
    entry = annotations.get(field_name)
    if isinstance(entry, dict):
        val = entry.get("confidence")
        if isinstance(val, (int, float)):
            return max(0.0, min(1.0, float(val)))
    elif isinstance(entry, (int, float)):
        return max(0.0, min(1.0, float(entry)))
    return None


def _extract_source_location(field_name: str, source_map: Any) -> Optional[str]:
    if not isinstance(source_map, dict):
        return None
    loc = source_map.get(field_name)
    if loc is None:
        return None
    if isinstance(loc, str):
        return loc[:200]
    return json.dumps(loc, ensure_ascii=False)[:200]


def validate_extracted_document(
    *,
    evidence_id: str,
    claim_id: Optional[str],
    original_sha256: str,
    document_type: DocumentType,
    operation: Literal["parse", "extract"],
    sarvam_job_id: str,
    sarvam_status: str,
    extracted_payload: Dict[str, Any],
    source_map: Any = None,
    annotations: Any = None,
) -> DocumentExtractionResult:
    """Validate Document AI output into strict Pydantic schema with reviewer flags."""
    fields: List[ExtractedField] = []
    review_reasons: List[str] = []

    if sarvam_status == "partially_completed":
        review_reasons.append("Sarvam Document AI returned partially_completed status.")
    elif sarvam_status in ("failed", "rejected"):
        review_reasons.append(f"Sarvam Document AI ended in terminal state '{sarvam_status}'.")

    expected_names = DOCUMENT_TYPES.get(document_type, DOCUMENT_TYPES["supporting_document"])
    if operation == "extract":
        for fname in expected_names:
            val = extracted_payload.get(fname)
            conf = _extract_confidence(fname, annotations)
            src = _extract_source_location(fname, source_map)
            if conf is not None and conf < LOW_CONFIDENCE_THRESHOLD and val is not None:
                review_reasons.append(f"Low confidence ({conf:.2f}) on extracted field '{fname}'.")
            fields.append(
                ExtractedField(
                    field_name=fname,
                    value=val,
                    confidence=conf,
                    source_location=src,
                    extracted_vs_inferred="extracted" if src is not None or val is None else "inferred",
                    verified=False,
                )
            )
        if fields and all(f.value is None for f in fields):
            review_reasons.append("No fields could be extracted from the document.")

    return DocumentExtractionResult(
        evidence_id=evidence_id,
        claim_id=claim_id,
        original_sha256=original_sha256,
        document_type=document_type,
        operation=operation,
        sarvam_job_id=sarvam_job_id,
        sarvam_status=sarvam_status,
        fields=fields,
        raw_parsed_summary=extracted_payload if operation == "parse" else None,
        source_map=source_map,
        verified=False,
        requires_reviewer_review=bool(review_reasons),
        review_reasons=review_reasons,
        processed_at=datetime.now(timezone.utc).isoformat(),
    )


async def process_sarvam_doc_ai_job(
    *,
    job: Dict[str, Any],
    raw_bytes: bytes,
    original_sha256: str,
    set_stage: Any,
    doc_ai_client: Optional[SarvamDocumentAI] = None,
    poll_interval_seconds: float = 1.0,
    max_poll_attempts: int = 30,
) -> DocumentExtractionResult:
    """Execute an async Sarvam Document AI job inside the `evidence_jobs` worker.

    Persists ONLY a derived JSON artifact alongside the untouched WORM original evidence.
    """
    payload = job.get("payload") or {}
    evidence_id = str(job["evidence_id"])
    claim_id = job.get("claim_id")
    org_id = str(job.get("organisation_id") or "ORG-DEFAULT")
    actor_id = str(job.get("created_by_user_id") or "system")
    doc_type: DocumentType = payload.get("document_type") or "supporting_document"
    if doc_type not in DOCUMENT_TYPES:
        doc_type = "supporting_document"
    operation: Literal["parse", "extract"] = "parse" if payload.get("operation") == "parse" else "extract"
    filename = str(payload.get("filename") or f"{evidence_id}.pdf")
    content_type = str(payload.get("content_type") or "application/pdf")
    language = str(payload.get("language") or "en-IN")
    idem_key = str(job.get("idempotency_key") or build_idempotency_key(original_sha256, doc_type, operation))

    proc_mode = await get_organisation_processing_mode(org_id)
    doc_ai = doc_ai_client or SarvamDocumentAI()
    cfg = get_sarvam_config()

    import time

    started = time.perf_counter()
    try:
        await set_stage("sarvam_doc_ai_submit")
        sarvam_job_id = str(payload.get("sarvam_job_id") or "").strip()
        if not sarvam_job_id:
            if operation == "parse":
                ref = await doc_ai.submit_parse(
                    file_bytes=raw_bytes,
                    filename=filename,
                    content_type=content_type,
                    language=language,
                    output_format="json",
                    idempotency_key=idem_key,
                    processing_mode=proc_mode,
                )
            else:
                ref = await doc_ai.submit_extract(
                    file_bytes=raw_bytes,
                    filename=filename,
                    content_type=content_type,
                    extraction_schema=build_sarvam_json_schema(doc_type),
                    language=language,
                    output_format="json",
                    idempotency_key=idem_key,
                    processing_mode=proc_mode,
                )
            sarvam_job_id = ref.job_id

        await set_stage("sarvam_doc_ai_poll")
        terminal_status = "failed"
        for _ in range(max(1, int(max_poll_attempts))):
            status_resp = await doc_ai.get_status(sarvam_job_id, processing_mode=proc_mode)
            terminal_status = status_resp.status
            if terminal_status in DOC_AI_TERMINAL_STATES or status_resp.is_terminal:
                break
            await asyncio.sleep(max(0.05, float(poll_interval_seconds)))

        extracted_payload: Dict[str, Any] = {}
        source_map = None
        annotations = None
        if terminal_status in ("completed", "partially_completed"):
            await set_stage("sarvam_doc_ai_results")
            res = await doc_ai.get_results(sarvam_job_id, result_format="json", processing_mode=proc_mode)
            extracted_payload = res.extracted
            source_map = res.source_map
            annotations = res.annotations

        result = validate_extracted_document(
            evidence_id=evidence_id,
            claim_id=claim_id,
            original_sha256=original_sha256,
            document_type=doc_type,
            operation=operation,
            sarvam_job_id=sarvam_job_id,
            sarvam_status=terminal_status,
            extracted_payload=extracted_payload,
            source_map=source_map,
            annotations=annotations,
        )

        # Store derived JSON artifact ONLY in derived bucket (never overwrite WORM original!)
        storage = get_storage_service()
        derived_bytes = result.model_dump_json(indent=2).encode("utf-8")
        stored = await storage.put_derived_artifact(
            org_id=org_id,
            claim_id=str(claim_id or "documents"),
            artifact_type="sarvam_doc_ai",
            artifact_id=f"{evidence_id}_{doc_type}",
            data_bytes=derived_bytes,
            ext="json",
            content_type="application/json",
        )
        result.derived_artifact_bucket = stored.bucket
        result.derived_artifact_key = stored.key

        observe_stage_latency("sarvam_doc_ai", time.perf_counter() - started, status=terminal_status)
        await record_cost_entry(
            organisation_id=org_id,
            claim_id=claim_id,
            stage="vision_worker",
            provider="sarvam-doc-ai",
            model=f"doc-ai-{operation}",
            units=1.0,
        )

        await log_audit_event(
            user_id=actor_id,
            organisation_id=org_id,
            claim_id=claim_id,
            action="SARVAM_DOC_AI_COMPLETED",
            details=(
                f"Sarvam Document AI {operation} for evidence '{evidence_id}' ({doc_type}) "
                f"finished with status='{terminal_status}', review_required={result.requires_reviewer_review}."
            ),
            resource_type="evidence",
            resource_id=evidence_id,
            outcome="SUCCESS" if terminal_status in ("completed", "partially_completed") else "FAILURE",
        )
        if claim_id:
            try:
                await append_ledger_event(
                    organisation_id=org_id,
                    claim_id=claim_id,
                    event_type="document_extracted_derived",
                    actor_id=actor_id,
                    payload={
                        "evidence_id": evidence_id,
                        "original_sha256": original_sha256,
                        "document_type": doc_type,
                        "operation": operation,
                        "provider": "sarvam-doc-ai",
                        "sarvam_job_id": sarvam_job_id,
                        "sarvam_status": terminal_status,
                        "derived_artifact_key": stored.key,
                        "verified": False,
                        "requires_reviewer_review": result.requires_reviewer_review,
                    },
                )
            except Exception as ledger_exc:
                logger.warning("Failed to append document_extracted_derived ledger event (%s).", type(ledger_exc).__name__)
        return result
    except IndiaResidencyViolationError:
        observe_stage_latency("sarvam_doc_ai", time.perf_counter() - started, status="blocked")
        record_provider_failure("sarvam_doc_ai", "sarvam-doc-ai", "IndiaResidencyViolationError")
        raise
    except SarvamError as exc:
        observe_stage_latency("sarvam_doc_ai", time.perf_counter() - started, status="error")
        record_provider_failure("sarvam_doc_ai", "sarvam-doc-ai", exc.code)
        logger.warning("Sarvam Document AI failed for %s (%s).", evidence_id, exc.code)
        raise
    finally:
        del cfg
