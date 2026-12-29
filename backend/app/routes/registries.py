"""Consent-First DigiLocker (API Setu) RC/DL Routes with OCR/Manual Fallback [S4.8][G-18].

Endpoints:
- GET  /api/v1/registries/digilocker/authorize?claim_id=...  — Create OAuth2 + PKCE redirect (requires explicit consent)
- GET  /api/v1/registries/digilocker/callback                — Handle code / access_denied / expired token & persist RC/DL
- POST /api/v1/registries/fallback-upload                    — Safe RC/DL image upload fallback (OCR/manual)
- GET  /api/v1/registries/{claim_id}                         — Read normalized registry verifications for a claim
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile

from ..auth import get_current_user
from ..authorization import authorize_claim_access
from ..database import get_claim, get_db_tx, log_audit_event, update_claim_record
from ..i18n import get_privacy_notice
from ..integrations.digilocker import (
    DigiLockerClient,
    DigiLockerConsentDeniedError,
    DigiLockerError,
    DigiLockerTokenExpiredError,
    FallbackDocumentVerifier,
    persist_registry_verification,
)
from ..ledger import append_ledger_event
from ..models import ExternalRegistryChecks, MotorAdjusterPlaceholders

v1_registries_router = APIRouter(prefix="/v1/registries", tags=["DigiLocker & External Registries (S4.8)"])

_default_digilocker_client: Optional[DigiLockerClient] = None


def get_digilocker_client() -> DigiLockerClient:
    """Dependency hook returning the active DigiLockerClient (overridable in contract tests)."""
    global _default_digilocker_client
    if _default_digilocker_client is None:
        _default_digilocker_client = DigiLockerClient()
    return _default_digilocker_client


def set_digilocker_client_override(client: Optional[DigiLockerClient]) -> None:
    global _default_digilocker_client
    _default_digilocker_client = client


async def _merge_claim_registry_checks(
    *,
    claim_id: str,
    records: List[Dict[str, Any]],
) -> None:
    """Persist verified RC/DL metadata into `claims.adjuster_assessment_json.external_registry_checks`."""
    claim = await get_claim(claim_id)
    if not claim:
        return
    adj = claim.insurer_adjuster_data or MotorAdjusterPlaceholders()
    erc = adj.external_registry_checks or ExternalRegistryChecks()
    existing_list = list(erc.registry_verifications or [])

    rc_ver = erc.rc_verification
    dl_ver = erc.dl_verification
    vahan_status = erc.vahan_status
    sarathi_status = erc.sarathi_dl_status

    for rec in records:
        existing_list.append(rec)
        if rec.get("doc_type") == "RVCR":
            rc_ver = rec
            if rec.get("source") == "digilocker" and rec.get("status") == "verified":
                vahan_status = "verified_digilocker"
            elif rec.get("status") in ("ocr_extracted", "manual_declared"):
                vahan_status = f"fallback_{rec.get('source')}"
        elif rec.get("doc_type") == "DRVLC":
            dl_ver = rec
            if rec.get("source") == "digilocker" and rec.get("status") == "verified":
                sarathi_status = "verified_digilocker"
            elif rec.get("status") in ("ocr_extracted", "manual_declared"):
                sarathi_status = f"fallback_{rec.get('source')}"

    new_erc = ExternalRegistryChecks(
        engine_number=erc.engine_number,
        chassis_vin_number=erc.chassis_vin_number,
        vahan_status=vahan_status,
        sarathi_dl_status=sarathi_status,
        iib_cross_claim_status=erc.iib_cross_claim_status,
        edar_sync_status=erc.edar_sync_status,
        rc_verification=rc_ver,
        dl_verification=dl_ver,
        registry_verifications=existing_list[-20:],
    )
    new_adj = MotorAdjusterPlaceholders(
        insurer_policy_master=adj.insurer_policy_master,
        external_registry_checks=new_erc,
        surveyor_assessment=adj.surveyor_assessment,
    )
    await update_claim_record(
        claim_id,
        {"adjuster_assessment_json": json.dumps(new_adj.model_dump(), ensure_ascii=False)},
    )


@v1_registries_router.get("/digilocker/authorize")
async def digilocker_authorize_endpoint(
    claim_id: str = Query(..., min_length=1),
    language: str = Query(default="en-IN"),
    consent_granted: bool = Query(default=True),
    consent_ledger_id: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Initiate consent-first DigiLocker OAuth2 + PKCE flow for RC (RVCR) & DL (DRVLC)."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    actor_id = str(current_user.get("sub") or "UNKNOWN")
    org_id = str(claim.organisation_id or current_user.get("org_id") or "ORG-DEFAULT")
    notice = get_privacy_notice(language)
    now_iso = datetime.now(timezone.utc).isoformat()

    if not consent_granted:
        cid = consent_ledger_id or f"CNS-DL-{uuid4().hex[:8].upper()}"
        entry = await append_ledger_event(
            organisation_id=org_id,
            claim_id=claim.id,
            event_type="consent_withdrawn",
            actor_id=actor_id,
            payload={
                "consent_id": cid,
                "consent_type": "digilocker",
                "shown_or_played_hash": notice["sha256"],
                "language": notice["language"],
                "privacy_notice_version": notice["privacy_notice_version"],
                "timestamp": now_iso,
                "withdrawn": True,
                "withdrawal_reason": "digilocker_consent_denied_by_claimant",
            },
        )
        return {
            "status": "consent_denied",
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "consent_ledger_id": cid,
            "consent_ledger_seq": int(entry["seq"]),
            "message": "DigiLocker consent declined. Please continue with manual or OCR RC/DL photo upload.",
        }

    # Resolve or create explicit ledger-recorded consent event
    eff_consent_id = (consent_ledger_id or f"CNS-DL-{uuid4().hex[:8].upper()}").strip()
    consent_seq: Optional[int] = None
    if consent_ledger_id:
        async with get_db_tx(org_id=org_id, role=current_user.get("role")) as conn:
            existing = await conn.fetchrow(
                """
                SELECT seq FROM evidence_ledger
                WHERE claim_id = $1
                  AND event_type = 'consent_recorded'
                  AND payload_canonical_json->>'consent_id' = $2
                ORDER BY seq DESC LIMIT 1
                """,
                claim.id,
                eff_consent_id,
            )
            if existing:
                consent_seq = int(existing["seq"])

    if consent_seq is None:
        entry = await append_ledger_event(
            organisation_id=org_id,
            claim_id=claim.id,
            event_type="consent_recorded",
            actor_id=actor_id,
            payload={
                "consent_id": eff_consent_id,
                "consent_type": "digilocker",
                "shown_or_played_hash": notice["sha256"],
                "language": notice["language"],
                "privacy_notice_version": notice["privacy_notice_version"],
                "timestamp": now_iso,
                "withdrawn": False,
            },
        )
        consent_seq = int(entry["seq"])

    client = get_digilocker_client()
    if not client.is_configured:
        return {
            "status": "unavailable",
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "consent_ledger_id": eff_consent_id,
            "consent_ledger_seq": consent_seq,
            "message": "DigiLocker is not enabled for this tenant. Use safe OCR/manual RC & DL upload.",
        }

    auth_req = client.create_authorization_request(
        claim_id=claim.id,
        organisation_id=org_id,
        user_id=actor_id,
        consent_ledger_id=eff_consent_id,
        consent_ledger_seq=consent_seq,
    )
    return {
        "status": "authorization_required",
        "fallback_required": False,
        "consent_ledger_id": eff_consent_id,
        "consent_ledger_seq": consent_seq,
        **auth_req,
    }


@v1_registries_router.get("/digilocker/callback")
async def digilocker_callback_endpoint(
    state: str = Query(..., min_length=1),
    code: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    error_description: Optional[str] = Query(default=None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Handle DigiLocker OAuth2 callback (`consent_given`, `consent_denied`, `token_expired`)."""
    client = get_digilocker_client()
    pending, was_expired = client.state_store.pop(state)

    if pending is None:
        return {
            "status": "token_expired",
            "retry_required": True,
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "message": "DigiLocker session state is invalid or expired. Please restart consent or upload RC/DL manually.",
        }

    actor_id = str(current_user.get("sub") or pending.user_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    claim = await get_claim(pending.claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{pending.claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    # 1. Expired state token
    if was_expired:
        audit_entry = await append_ledger_event(
            organisation_id=pending.organisation_id,
            claim_id=pending.claim_id,
            event_type="consent_withdrawn",
            actor_id=actor_id,
            payload={
                "consent_id": pending.consent_ledger_id,
                "consent_type": "digilocker",
                "outcome": "token_expired",
                "timestamp": now_iso,
                "withdrawn": True,
                "withdrawal_reason": "digilocker_state_expired",
            },
        )
        return {
            "status": "token_expired",
            "claim_id": pending.claim_id,
            "retry_required": True,
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "consent_ledger_id": pending.consent_ledger_id,
            "ledger_entry_seq": int(audit_entry["seq"]),
            "message": "DigiLocker authorisation session expired. Please retry consent or continue with OCR/manual upload.",
        }

    # 2. Consent denied by user
    if error and error.strip().lower() in ("access_denied", "consent_denied"):
        denied_entry = await append_ledger_event(
            organisation_id=pending.organisation_id,
            claim_id=pending.claim_id,
            event_type="consent_withdrawn",
            actor_id=actor_id,
            payload={
                "consent_id": pending.consent_ledger_id,
                "consent_type": "digilocker",
                "outcome": "consent_denied",
                "timestamp": now_iso,
                "withdrawn": True,
                "withdrawal_reason": (error_description or "digilocker_access_denied")[:200],
            },
        )
        await log_audit_event(
            user_id=actor_id,
            organisation_id=pending.organisation_id,
            action="DIGILOCKER_CONSENT_DENIED",
            details=f"Claimant denied DigiLocker consent for claim {pending.claim_id}; OCR/manual fallback offered.",
            resource_type="claim",
            resource_id=pending.claim_id,
            outcome="SUCCESS",
        )
        return {
            "status": "consent_denied",
            "claim_id": pending.claim_id,
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "consent_ledger_id": pending.consent_ledger_id,
            "ledger_entry_seq": int(denied_entry["seq"]),
            "message": "DigiLocker consent was declined. You can upload RC and DL photos directly with OCR/manual fallback.",
        }

    if not code:
        raise HTTPException(status_code=400, detail="Missing authorisation code in DigiLocker callback.")

    # 3. Consent given -> exchange auth code for ephemeral token & pull RC/DL
    try:
        docs = await client.exchange_code_and_fetch_docs(
            code=code,
            code_verifier=pending.code_verifier,
        )
    except DigiLockerTokenExpiredError as exc:
        exp_entry = await append_ledger_event(
            organisation_id=pending.organisation_id,
            claim_id=pending.claim_id,
            event_type="consent_withdrawn",
            actor_id=actor_id,
            payload={
                "consent_id": pending.consent_ledger_id,
                "consent_type": "digilocker",
                "outcome": "token_expired",
                "timestamp": now_iso,
                "withdrawn": True,
                "withdrawal_reason": str(exc)[:200],
            },
        )
        return {
            "status": "token_expired",
            "claim_id": pending.claim_id,
            "retry_required": True,
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "consent_ledger_id": pending.consent_ledger_id,
            "ledger_entry_seq": int(exp_entry["seq"]),
            "message": "DigiLocker token expired during document retrieval. Please retry consent or use OCR/manual upload.",
        }
    except DigiLockerConsentDeniedError as exc:
        return {
            "status": "consent_denied",
            "claim_id": pending.claim_id,
            "fallback_required": True,
            "fallback_endpoint": "/api/v1/registries/fallback-upload",
            "message": str(exc),
        }
    except DigiLockerError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    saved_records: List[Dict[str, Any]] = []
    async with get_db_tx(org_id=pending.organisation_id, role=current_user.get("role")) as conn:
        for doc_type in ("RVCR", "DRVLC"):
            summary = docs.get(doc_type) or {}
            rec = await persist_registry_verification(
                conn=conn,
                organisation_id=pending.organisation_id,
                claim_id=pending.claim_id,
                doc_type=doc_type,
                source="digilocker",
                status="verified",
                consent_ledger_id=pending.consent_ledger_id,
                consent_ledger_seq=pending.consent_ledger_seq,
                summary_masked=summary,
                fetched_at_iso=now_iso,
            )
            saved_records.append(rec)

    await _merge_claim_registry_checks(claim_id=pending.claim_id, records=saved_records)
    await log_audit_event(
        user_id=actor_id,
        organisation_id=pending.organisation_id,
        action="DIGILOCKER_DOCS_VERIFIED",
        details=f"Verified RC/DL via DigiLocker for claim {pending.claim_id} (consent={pending.consent_ledger_id}).",
        resource_type="claim",
        resource_id=pending.claim_id,
        outcome="SUCCESS",
    )

    return {
        "status": "consent_given",
        "claim_id": pending.claim_id,
        "source": "digilocker",
        "fetched_at": now_iso,
        "consent_ledger_id": pending.consent_ledger_id,
        "consent_ledger_seq": pending.consent_ledger_seq,
        "documents": saved_records,
    }


@v1_registries_router.post("/fallback-upload")
async def fallback_registry_document_upload_endpoint(
    claim_id: str = Form(...),
    doc_type: str = Form(..., pattern="^(RVCR|DRVLC|rvcr|drvlc)$"),
    manual_number: Optional[str] = Form(default=None),
    file: UploadFile = File(...),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Safe OCR / manual fallback upload for RC (RVCR) or DL (DRVLC) images."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    raw_bytes = await file.read()
    verifier = FallbackDocumentVerifier()
    result = verifier.verify_upload(
        file_bytes=raw_bytes,
        filename=file.filename or f"{doc_type.lower()}.jpg",
        doc_type=doc_type,
        manual_number=manual_number,
    )

    org_id = str(claim.organisation_id or current_user.get("org_id") or "ORG-DEFAULT")
    async with get_db_tx(org_id=org_id, role=current_user.get("role")) as conn:
        saved = await persist_registry_verification(
            conn=conn,
            organisation_id=org_id,
            claim_id=claim.id,
            doc_type=result["doc_type"],
            source=result["source"],
            status=result["status"],
            consent_ledger_id=None,
            consent_ledger_seq=None,
            summary_masked=result["summary_masked"],
            fetched_at_iso=result["fetched_at"],
        )

    await _merge_claim_registry_checks(claim_id=claim.id, records=[saved])
    return {
        **saved,
        "quarantine_required": result["quarantine_required"],
        "error_code": result["error_code"],
    }


@v1_registries_router.get("/{claim_id}")
async def get_claim_registry_verifications_endpoint(
    claim_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Return normalized RC/DL registry verification records for a claim."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=False)

    org_id = str(claim.organisation_id or current_user.get("org_id") or "ORG-DEFAULT")
    async with get_db_tx(org_id=org_id, role=current_user.get("role")) as conn:
        rows = await conn.fetch(
            """
            SELECT id, doc_type, source, status, consent_ledger_id, consent_ledger_seq,
                   fetched_at, summary_masked_json
            FROM registry_verifications
            WHERE claim_id = $1
            ORDER BY created_at DESC
            """,
            claim.id,
        )

    records = []
    for r in rows:
        raw_sum = r["summary_masked_json"]
        parsed_sum = json.loads(raw_sum) if isinstance(raw_sum, str) else dict(raw_sum or {})
        records.append(
            {
                "id": str(r["id"]),
                "doc_type": str(r["doc_type"]),
                "source": str(r["source"]),
                "status": str(r["status"]),
                "consent_ledger_id": r["consent_ledger_id"],
                "consent_ledger_seq": int(r["consent_ledger_seq"]) if r["consent_ledger_seq"] is not None else None,
                "fetched_at": r["fetched_at"].isoformat() if r["fetched_at"] else None,
                "summary": parsed_sum,
            }
        )
    return {
        "claim_id": claim.id,
        "count": len(records),
        "verifications": records,
    }
