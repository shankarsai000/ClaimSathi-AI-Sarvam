"""Risk-Ordered Reviewer Queue, Override Feedback Loop & IRDAI Governance Metrics [S4.7][G-14].

Endpoints:
- GET  /api/v1/reviewer/queue                      — Risk-ordered claim queue w/ triage reasons & story consistency
- POST /api/v1/reviewer/claims/{claim_id}/override — Persist human override, audit log, ledger event & anonymized dataset row
- GET  /api/v1/reviewer/metrics                    — Live FP/FN override rates & pending dataset export count
- POST /api/v1/reviewer/overrides/export           — Export unexported anonymized overrides to eval/datasets/overrides_staging/
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..authorization import require_roles
from ..database import (
    get_all_claims,
    get_claim,
    get_claim_evidence,
    get_db_conn,
    log_audit_event,
)
from ..decisions.consistency import evaluate_story_damage_consistency
from ..decisions.triage_engine import evaluate_triage
from ..ledger import append_ledger_event
from ..privacy.redactor import redact_identifiers

v1_reviewer_router = APIRouter(prefix="/v1/reviewer", tags=["Reviewer Queue & Governance (S4.7)"])

REPO_ROOT = Path(__file__).resolve().parents[3]
OVERRIDES_STAGING_DIR = REPO_ROOT / "eval" / "datasets" / "overrides_staging"


class ReviewerClaimOverrideRequest(BaseModel):
    new_decision: str = Field(..., min_length=2, max_length=64)
    reason_code: str = Field(..., min_length=2, max_length=120)
    note: str = Field(..., min_length=3, max_length=2000)
    ai_original_outcome: Optional[str] = Field(default=None, max_length=64)
    evidence_id: Optional[str] = Field(default=None, max_length=128)


def _classify_override_kind(ai_outcome: str, human_decision: str, reason_code: str) -> str:
    rc = (reason_code or "").upper()
    ai_l = (ai_outcome or "").lower()
    hd_l = (human_decision or "").lower()
    if "FALSE_POSITIVE" in rc:
        return "false_positive"
    if "FALSE_NEGATIVE" in rc:
        return "false_negative"
    if hd_l in ("declined", "closed_declined_human"):
        return "confirmed_human_decline"
    if ai_l in ("desk_review", "field_survey", "review", "reject") and hd_l in ("fast_track", "pass", "approve", "approved"):
        return "false_positive"
    if ai_l in ("fast_track", "pass") and hd_l in ("desk_review", "field_survey", "review", "reject", "escalate"):
        return "false_negative"
    return "triage_deescalation" if hd_l in ("fast_track", "pass") else "triage_escalation"


def _build_triage_signals_for_claim(claim: Any, evidence_list: List[Any]) -> Dict[str, Any]:
    """Assemble triage input signals cleanly from claim + evidence records."""
    mform = getattr(claim, "motor_claim_form", None)
    ev_count = len(evidence_list)
    gallery = any((getattr(e, "capture_source", "gallery_upload") or "gallery_upload") != "live_camera" for e in evidence_list)
    delayed = any(bool(getattr(e, "delayed_upload", False)) for e in evidence_list)
    quarantined = any(bool(getattr(e, "quarantined", False)) for e in evidence_list)
    open_flag = any(bool(getattr(e.screening, "requires_human_review", False)) for e in evidence_list if getattr(e, "screening", None))
    dup_hit = any(
        getattr(e.screening, "duplicate_status", None) is not None
        and getattr(e.screening.duplicate_status, "value", str(e.screening.duplicate_status)) != "unique"
        for e in evidence_list
        if getattr(e, "screening", None)
    )
    max_spoof = 0.0
    damages_for_consistency: List[Dict[str, Any]] = []
    for e in evidence_list:
        sc = getattr(e, "screening", None)
        if sc is not None:
            if getattr(sc, "c2pa_found", False) or getattr(sc, "synthid_found", False):
                max_spoof = max(max_spoof, 0.72)
            elif getattr(sc, "requires_human_review", False):
                max_spoof = max(max_spoof, 0.35)
        raw_desc = str(getattr(e, "label", "") or "")
        if raw_desc:
            damages_for_consistency.append({"part_name": raw_desc, "class_name": raw_desc})

    statement_text = " ".join(
        p for p in [getattr(claim, "damage_description", ""), getattr(claim, "detailed_statement", ""), getattr(claim, "transcript", "")] if p
    )
    consistency = evaluate_story_damage_consistency(statement_text, damages_for_consistency)

    est_high = float(getattr(mform, "approx_estimated_repair_cost_inr", 0) or 0) * 1.15 if mform else 0.0
    injury_or_tp = bool(getattr(mform, "injury_or_third_party_flag", False)) if mform else False
    loss_type = str(getattr(mform, "loss_type", "own_damage_accident") or "own_damage_accident") if mform else "own_damage_accident"
    dl_mismatch = bool(getattr(mform, "driver_license_mismatch_warning", None)) if mform else False

    missing_compulsory = any(
        not str(getattr(claim, attr, "") or "").strip()
        for attr in ("policy_reference", "incident_location", "incident_date", "damage_description")
    )

    signals = {
        "estimate_band_high_inr": est_high,
        "loss_type": loss_type,
        "injury_or_third_party": injury_or_tp,
        "structural_total_loss_cue": False,
        "duplicate_hit": dup_hit,
        "max_spoof_risk": max_spoof,
        "story_consistency": consistency["status"],
        "plate_mismatch": dl_mismatch,
        "binding_requires_review": dl_mismatch,
        "open_integrity_flag": open_flag,
        "quarantined_file_present": quarantined,
        "gallery_upload_present": gallery,
        "delayed_upload_present": delayed,
        "missing_compulsory_items": missing_compulsory,
        "evidence_count": ev_count,
    }
    return {"signals": signals, "consistency": consistency}


def _export_records_to_jsonl(records: List[Dict[str, Any]], output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = output_dir / f"overrides_export_{ts}_{uuid4().hex[:6]}.jsonl"
    with out_path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    return out_path


@v1_reviewer_router.get("/queue")
async def get_reviewer_queue_endpoint(
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "surveyor", "org_admin", "platform_admin", "auditor_readonly")
    ),
):
    """Return org-scoped claims ordered by composite risk score descending."""
    org_id = str(current_user.get("org_id") or "ORG-DEFAULT")
    role = str(current_user.get("role") or "")
    actor_id = str(current_user.get("sub") or current_user.get("customer_id") or "REV-UNKNOWN")
    claims = await get_all_claims(
        org_id=None if role == "platform_admin" else org_id,
        actor_id=actor_id,
        actor_role=role,
    )

    # Fetch per-claim override counts in one query
    override_counts: Dict[str, int] = {}
    async with get_db_conn() as conn:
        rows = await conn.fetch(
            "SELECT claim_id, COUNT(*) AS cnt FROM override_dataset_feedback WHERE ($1 = 'platform_admin' OR organisation_id = $2) GROUP BY claim_id",
            role,
            org_id,
        )
        for r in rows:
            override_counts[str(r["claim_id"])] = int(r["cnt"])

    items: List[Dict[str, Any]] = []
    for claim in claims:
        ev_list = await get_claim_evidence(claim.id)
        built = _build_triage_signals_for_claim(claim, ev_list)
        triage = evaluate_triage(built["signals"])
        items.append(
            {
                "claim_id": claim.id,
                "organisation_id": getattr(claim, "organisation_id", org_id),
                "status": claim.status.value if hasattr(claim.status, "value") else str(claim.status),
                "vehicle_type": claim.vehicle_type,
                "vehicle_make_model": claim.vehicle_make_model,
                "composite_risk_score": triage["composite_risk_score"],
                "triage_outcome": triage["outcome"],
                "triage_decision_table_version": triage["triage_decision_table_version"],
                "reason_codes": triage["reason_codes"],
                "reasons": triage["reasons"],
                "story_consistency": built["consistency"]["status"],
                "story_consistency_reasons": built["consistency"]["reasons"],
                "estimate_band_high_inr": built["signals"]["estimate_band_high_inr"],
                "evidence_count": built["signals"]["evidence_count"],
                "override_count": override_counts.get(claim.id, 0),
                "automated_decline_possible": False,
                "created_at": claim.created_at.isoformat() if hasattr(claim.created_at, "isoformat") else str(claim.created_at),
            }
        )

    items.sort(key=lambda x: (-float(x["composite_risk_score"]), x["claim_id"]))
    return {
        "total": len(items),
        "automated_decline_possible": False,
        "queue": items,
    }


@v1_reviewer_router.post("/claims/{claim_id}/override")
async def override_claim_triage_endpoint(
    claim_id: str,
    payload: ReviewerClaimOverrideRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "surveyor", "org_admin", "platform_admin")
    ),
):
    """Record a human reviewer override, append immutable ledger event & stage anonymized dataset row."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    org_id = str(current_user.get("org_id") or "ORG-DEFAULT")
    reviewer_id = str(current_user.get("sub") or current_user.get("customer_id") or "REV-UNKNOWN")
    reviewer_role = str(current_user.get("role") or "reviewer")
    claim_org = str(getattr(claim, "organisation_id", org_id) or org_id)
    if reviewer_role != "platform_admin" and claim_org != org_id:
        raise HTTPException(status_code=403, detail="Cross-organisation claim override forbidden.")

    ev_list = await get_claim_evidence(claim.id)
    built = _build_triage_signals_for_claim(claim, ev_list)
    triage = evaluate_triage(built["signals"])

    ai_orig = (payload.ai_original_outcome or triage["outcome"]).strip()
    override_kind = _classify_override_kind(ai_orig, payload.new_decision, payload.reason_code)
    redacted_note, _ = redact_identifiers(payload.note.strip())
    redacted_note = re.sub(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", "[EMAIL_REDACTED]", redacted_note)

    # Anonymized dataset payload (ZERO PII: no claimant name, phone, email, policy no., plate)
    anonymized_payload = {
        "vehicle_type": claim.vehicle_type,
        "vehicle_make_model": claim.vehicle_make_model,
        "story_consistency": built["consistency"]["status"],
        "triage_outcome": triage["outcome"],
        "triage_reason_codes": triage["reason_codes"],
        "estimate_band_high_inr": built["signals"]["estimate_band_high_inr"],
        "evidence_count": built["signals"]["evidence_count"],
        "max_spoof_risk": built["signals"]["max_spoof_risk"],
        "duplicate_hit": built["signals"]["duplicate_hit"],
        "override_kind": override_kind,
        "human_decision": payload.new_decision.strip(),
        "reason_code": payload.reason_code.strip().upper(),
    }

    override_id = f"OVR-{uuid4().hex[:12].upper()}"
    async with get_db_conn() as conn:
        await conn.execute(
            """
            INSERT INTO override_dataset_feedback (
                id, organisation_id, claim_id, evidence_id,
                reviewer_id, reviewer_role, ai_original_outcome, human_decision,
                override_kind, reason_code, reviewer_note_anonymized,
                triage_table_version, composite_risk_score, payload_anonymized_json
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14::jsonb)
            """,
            override_id,
            claim_org,
            claim.id,
            payload.evidence_id,
            reviewer_id,
            reviewer_role,
            ai_orig,
            payload.new_decision.strip(),
            override_kind,
            payload.reason_code.strip().upper(),
            redacted_note,
            triage["triage_decision_table_version"],
            float(triage["composite_risk_score"]),
            json.dumps(anonymized_payload, ensure_ascii=False),
        )

    await log_audit_event(
        user_id=reviewer_id,
        organisation_id=claim_org,
        action="REVIEWER_CLAIM_OVERRIDE",
        details=f"{reviewer_role} ({reviewer_id}) overrode {ai_orig} -> {payload.new_decision} [{payload.reason_code.upper()}].",
        resource_type="claim",
        resource_id=claim.id,
        outcome="SUCCESS",
    )

    ledger_row = await append_ledger_event(
        organisation_id=claim_org,
        claim_id=claim.id,
        event_type="manual_override",
        actor_id=reviewer_id,
        payload={
            "override_id": override_id,
            "ai_original_outcome": ai_orig,
            "human_decision": payload.new_decision.strip(),
            "override_kind": override_kind,
            "reason_code": payload.reason_code.strip().upper(),
            "triage_table_version": triage["triage_decision_table_version"],
        },
    )

    return {
        "override_id": override_id,
        "claim_id": claim.id,
        "ai_original_outcome": ai_orig,
        "new_decision": payload.new_decision.strip(),
        "override_kind": override_kind,
        "reason_code": payload.reason_code.strip().upper(),
        "reviewer_note_anonymized": redacted_note,
        "ledger_seq": int(ledger_row["seq"]) if isinstance(ledger_row, dict) and "seq" in ledger_row else None,
        "feedback_recorded": True,
    }


@v1_reviewer_router.get("/metrics")
async def get_reviewer_governance_metrics_endpoint(
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "surveyor", "org_admin", "platform_admin", "auditor_readonly")
    ),
):
    """Return live FP/FN override rates and dataset-feedback queue counts."""
    org_id = str(current_user.get("org_id") or "ORG-DEFAULT")
    role = str(current_user.get("role") or "")
    async with get_db_conn() as conn:
        rows = await conn.fetch(
            """
            SELECT override_kind, reason_code, exported_to_golden
            FROM override_dataset_feedback
            WHERE ($1 = 'platform_admin' OR organisation_id = $2)
            """,
            role,
            org_id,
        )

    total = len(rows)
    fp = sum(1 for r in rows if r["override_kind"] == "false_positive")
    fn = sum(1 for r in rows if r["override_kind"] == "false_negative")
    pending = sum(1 for r in rows if not bool(r["exported_to_golden"]))
    breakdown: Dict[str, int] = {}
    for r in rows:
        rc = str(r["reason_code"])
        breakdown[rc] = breakdown.get(rc, 0) + 1

    return {
        "total_overrides": total,
        "false_positive_overrides": fp,
        "false_negative_overrides": fn,
        "fp_rate": round(fp / max(1, total), 4) if total else 0.0,
        "fn_rate": round(fn / max(1, total), 4) if total else 0.0,
        "reason_code_breakdown": breakdown,
        "pending_golden_export_count": pending,
        "automated_decline_possible": False,
    }


@v1_reviewer_router.post("/overrides/export")
async def export_overrides_endpoint(
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "org_admin", "platform_admin")
    ),
):
    """Export unexported anonymized override feedback rows to eval/datasets/overrides_staging/."""
    org_id = str(current_user.get("org_id") or "ORG-DEFAULT")
    role = str(current_user.get("role") or "")
    async with get_db_conn() as conn:
        rows = await conn.fetch(
            """
            SELECT id, organisation_id, claim_id, evidence_id, ai_original_outcome,
                   human_decision, override_kind, reason_code, reviewer_note_anonymized,
                   triage_table_version, composite_risk_score, payload_anonymized_json, created_at
            FROM override_dataset_feedback
            WHERE exported_to_golden = FALSE
              AND ($1 = 'platform_admin' OR organisation_id = $2)
            ORDER BY created_at ASC
            """,
            role,
            org_id,
        )
        if not rows:
            return {"exported_count": 0, "output_file": None}

        records: List[Dict[str, Any]] = []
        ids: List[str] = []
        for r in rows:
            ids.append(str(r["id"]))
            payload = r["payload_anonymized_json"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            records.append(
                {
                    "id": str(r["id"]),
                    "ai_original_outcome": str(r["ai_original_outcome"]),
                    "human_decision": str(r["human_decision"]),
                    "override_kind": str(r["override_kind"]),
                    "reason_code": str(r["reason_code"]),
                    "reviewer_note_anonymized": str(r["reviewer_note_anonymized"]),
                    "triage_table_version": str(r["triage_table_version"]),
                    "composite_risk_score": float(r["composite_risk_score"]),
                    "signals": payload,
                    "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else str(r["created_at"]),
                }
            )
        out_path = _export_records_to_jsonl(records, OVERRIDES_STAGING_DIR)
        await conn.execute(
            "UPDATE override_dataset_feedback SET exported_to_golden = TRUE, exported_at = NOW() WHERE id = ANY($1::text[])",
            ids,
        )

    rel_out = str(out_path.relative_to(REPO_ROOT)).replace("\\", "/")
    return {
        "exported_count": len(records),
        "output_file": rel_out,
    }
