"""
Claims, Dossier Generation & Mock Insurer Gateway Routes for ClaimSathi AI (Phases 1–7).
Enforces customer identity verification and claim-level ownership controls (Sprint 1).
"""

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any
from uuid import uuid4
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, Field

from ..config import get_settings
from ..models import (
    ClaimCreateRequest,
    ClaimUpdateRequest,
    ClaimCreateResponse,
    ClaimDetailResponse,
    ClaimListResponse,
    ClaimRecord,
    ClaimStatus,
    TimelineEvent,
    TranscriptRequest,
    TranscriptResponse,
    InsurerSubmissionRequest,
    InsurerSubmissionResponse,
    MotorClaimFormDetails,
    MotorAdjusterPlaceholders,
    AdjusterAssessmentUpdateRequest,
    mask_pii_value,
)
from ..auth import (
    DEFAULT_ORG_ID,
    get_current_user,
    get_optional_user,
    get_user_org_id,
    get_user_role,
    is_privileged_reviewer,
    decode_access_token,
    create_media_ticket,
    verify_media_ticket,
)
from ..authorization import (
    authorize_claim_access,
    authorize_evidence_verification_access,
    get_authorized_claim_or_demo,
    require_privileged_reviewer,
    require_roles,
)
from ..database import (
    insert_claim,
    get_claim,
    get_all_claims,
    get_timeline,
    update_claim_record,
    generate_next_cs_claim_id,
    get_claim_evidence,
    get_claim_reports,
    get_user_profile,
    get_claim_insurer_submissions,
    add_timeline_event,
    log_audit_event,
    delete_claim_record,
    get_evidence_verification_by_id,
    update_evidence_verification_record,
)
from ..dossier_engine import (
    generate_claim_dossier_and_report,
    submit_to_mock_insurer_gateway,
    render_dossier_pdf_bytes,
    render_localized_dossier_html,
)
from ..providers.conversation import process_conversational_turn
from ..providers.transcription import (
    MockTranscriptionProvider,
    detect_conversation_language,
    extract_claim_fields,
    extract_multimodal_slots,
    generate_assistant_dialogue,
    validate_and_normalize_field_answer,
)

router = APIRouter(prefix="/claims", tags=["Claims, Dossier & Insurer Gateway"])
v1_claims_router = APIRouter(prefix="/v1/claims", tags=["Claims Lifecycle v1"])
transcription = MockTranscriptionProvider()


def _is_two_wheeler_claim(vehicle_type: Optional[str], claimed_vehicle_type: Optional[str]) -> Optional[bool]:
    if claimed_vehicle_type == "two_wheeler":
        return True
    if claimed_vehicle_type == "four_wheeler":
        return False
    vt = (vehicle_type or "").strip().lower()
    if vt in ("bike", "scooter", "motorcycle", "two_wheeler", "2w"):
        return True
    if vt in ("car", "suv", "sedan", "hatchback", "four_wheeler", "4w"):
        return False
    return None


def normalize_and_validate_motor_form(
    form: Optional[MotorClaimFormDetails],
    vehicle_type: Optional[str],
    claimed_vehicle_type: Optional[str],
) -> Optional[MotorClaimFormDetails]:
    """
    Auto-fill owner-driver defaults, stamp DPDP consent timestamp, flag 2W/4W DL mismatches,
    and enforce conditional Group B/C rules only when formal submission (dpdp_consent_granted=True) is submitted.
    """
    if form is None:
        return None

    updated = form.model_copy()

    # Auto-fill driver details when policyholder/owner was driving
    if updated.driver_was_owner is True:
        if not (updated.driver_name or "").strip() and (updated.claimant_name or "").strip():
            updated.driver_name = updated.claimant_name.strip()
        if not (updated.driver_address or "").strip() and (updated.residential_address or "").strip():
            updated.driver_address = updated.residential_address.strip()
        if not updated.driver_relationship:
            updated.driver_relationship = "owner"

    # Stamp ISO-8601 DPDP consent timestamp if granted
    if updated.dpdp_consent_granted is True and not updated.dpdp_consent_timestamp:
        updated.dpdp_consent_timestamp = datetime.now(timezone.utc).isoformat()

    # Check 2W vs 4W DL class mismatch warning (unless theft or parked unattended)
    is_2w = _is_two_wheeler_claim(vehicle_type, claimed_vehicle_type)
    if (
        updated.loss_type != "theft"
        and updated.vehicle_was_parked_unattended is not True
        and updated.driver_license_class
        and is_2w is not None
    ):
        if is_2w and updated.driver_license_class in ("LMV", "HMV"):
            updated.driver_license_mismatch_warning = (
                "DL Class Mismatch: LMV/HMV license selected for a 2-Wheeler claim (MCWG/MCWOG expected)."
            )
        elif (not is_2w) and updated.driver_license_class in ("MCWG", "MCWOG"):
            updated.driver_license_mismatch_warning = (
                "DL Class Mismatch: 2-Wheeler license (MCWG/MCWOG) selected for a 4-Wheeler claim (LMV expected)."
            )
        else:
            updated.driver_license_mismatch_warning = None

    # Enforce compulsory & conditional Group B/C fields strictly on formal confirmed form submission
    if updated.dpdp_consent_granted is True:
        if updated.truthfulness_declaration_accepted is False:
            raise HTTPException(
                status_code=422,
                detail="Truthfulness declaration must be accepted before final submission.",
            )
        if updated.other_insurance_exists is True and not (updated.other_insurance_details or "").strip():
            raise HTTPException(
                status_code=422,
                detail="Other insurance details are required when another active policy is declared.",
            )
        if updated.claim_settlement_mode == "reimbursement":
            missing_bank = [
                lbl
                for attr, lbl in (
                    ("bank_account_holder_name", "Account Holder Name"),
                    ("bank_account_number", "Bank Account Number"),
                    ("bank_ifsc_code", "Bank IFSC Code"),
                )
                if not (getattr(updated, attr) or "").strip()
            ]
            if missing_bank:
                raise HTTPException(
                    status_code=422,
                    detail=f"Reimbursement bank details required: {', '.join(missing_bank)}.",
                )
        if updated.police_fir_lodged_flag is True:
            if not (updated.fir_or_gd_number or "").strip() or not (updated.police_station_name or "").strip():
                raise HTTPException(
                    status_code=422,
                    detail="FIR/GD Number and Police Station Name are required when police FIR is lodged.",
                )
        if updated.loss_type == "theft" and updated.financier_hypothecated is True:
            if not (updated.financier_name or "").strip():
                raise HTTPException(
                    status_code=422,
                    detail="Financier name is required when the stolen vehicle is hypothecated.",
                )
        if (
            updated.loss_type != "theft"
            and updated.vehicle_was_parked_unattended is not True
            and updated.driver_was_owner is False
            and not (updated.driver_name or "").strip()
        ):
            raise HTTPException(
                status_code=422,
                detail="Driver name is required when a non-owner was driving the vehicle.",
            )

    return updated


def sanitize_claim_for_response(claim: ClaimRecord, summary_mode: bool = False) -> ClaimRecord:
    """Apply PII masking (designed for DPDP Act, 2023 & DPDP Rules, 2025) via mask_pii_value on bank/DL/mobile fields."""
    if not claim.motor_claim_form:
        return claim
    masked_form = claim.motor_claim_form.masked_copy(mask_all_sensitive=summary_mode)
    return claim.model_copy(update={"motor_claim_form": masked_form})


def _merge_motor_form(existing: MotorClaimFormDetails, incoming: MotorClaimFormDetails) -> MotorClaimFormDetails:
    base_data = existing.model_dump()
    patch_data = incoming.model_dump(exclude_unset=True)
    for k, v in patch_data.items():
        base_data[k] = v
    return MotorClaimFormDetails(**base_data)


@router.post("/transcribe", response_model=TranscriptResponse)
async def transcribe_audio(request: TranscriptRequest):
    """Simulate voice transcription and field extraction (Phase 1 compatibility)."""
    scenario = transcription.get_mock_scenario()
    fields, missing = transcription.extract_fields(scenario)
    return TranscriptResponse(
        transcript=scenario["transcript"],
        language=request.language,
        is_mock=True,
        fields=fields,
        missing_fields=missing,
    )


@router.post("/extract-text")
async def extract_text_intake(
    payload: dict,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Phase 2 & 3 Stateful Multilingual Intake:
    Extracts structured claim fields and generates natural, context-aware conversational
    replies without re-asking already captured details.
    """
    from ..privacy import IndiaResidencyViolationError

    text = (payload.get("text") or "").strip()
    language_hint = payload.get("language") or "indic-auto"
    known_fields = payload.get("known_fields")
    history = payload.get("history")
    expected_field = payload.get("expected_field")
    if not text:
        raise HTTPException(status_code=400, detail="Incident description text is required.")

    known_motor_slots = payload.get("known_motor_slots")
    org_id = get_user_org_id(current_user) if current_user else None
    try:
        conv = await process_conversational_turn(
            message=text,
            language=language_hint,
            known_fields=known_fields if isinstance(known_fields, dict) else None,
            history=history if isinstance(history, list) else None,
            expected_field=expected_field,
            known_motor_slots=known_motor_slots if isinstance(known_motor_slots, dict) else None,
            organisation_id=org_id,
        )
    except IndiaResidencyViolationError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    return {
        "transcript": text,
        "detected_language": conv["assistant_language"],
        "fields": [f.model_dump() for f in conv["fields"]],
        "missing_fields": conv["missing_fields"],
        "known_fields": conv["known_fields"],
        "assistant_dialogue": conv["reply_text"],
        "assistant_speech_text": conv.get("assistant_speech_text") or conv["reply_text"],
        "assistant_language": conv["assistant_language"],
        "claimed_vehicle_type": conv.get("claimed_vehicle_type"),
        "vehicle_make_model": conv.get("vehicle_make_model"),
        "vehicle_registration": conv.get("vehicle_registration"),
        "claimed_registration": conv.get("claimed_registration"),
        "motor_slots": conv.get("motor_slots"),
        "damage_keywords": conv.get("damage_keywords", []),
        "incident_description": conv.get("incident_description"),
        "is_complete": conv["is_complete"],
        "no_speech_detected": conv.get("no_speech_detected", False),
        "reasoning_trace": (
            conv["reasoning_trace"].model_dump()
            if hasattr(conv.get("reasoning_trace"), "model_dump")
            else conv.get("reasoning_trace")
        ),
    }


@router.post("/validate-field-answer")
async def validate_field_answer_endpoint(payload: dict):
    """
    Strictly validate a user's follow-up answer against the expected field type
    and normalize the value into clean English for insurance company submission.
    """
    target_field = (payload.get("target_field") or "").strip()
    raw_answer = (payload.get("answer") or "").strip()
    language = payload.get("language") or "en-IN"
    if not target_field or not raw_answer:
        raise HTTPException(status_code=400, detail="target_field and answer are required.")
    return validate_and_normalize_field_answer(
        target_field=target_field,
        raw_answer=raw_answer,
        language=language,
    )


@router.post("/", response_model=ClaimCreateResponse, status_code=201)
async def create_claim(
    request: ClaimCreateRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
    authorization: Optional[str] = Header(None),
):
    """
    Create a claim case from extracted & confirmed fields.
    Security: Always derives customer identity strictly from the verified authentication context.
    Never trusts client-supplied customer_id in request bodies.
    """
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"
    now = datetime.now(timezone.utc)
    cs_id = await generate_next_cs_claim_id()

    # Sprint 1.8: Evidence Validation Gatekeeper for Claim Creation
    ev_record = None
    if request.evidence_id:
        ev_record = await get_evidence_verification_by_id(request.evidence_id)
        if not ev_record:
            raise HTTPException(
                status_code=404,
                detail=f"Evidence verification '{request.evidence_id}' not found.",
            )
        if current_user:
            await authorize_evidence_verification_access(ev_record, current_user)
        if ev_record["decision"] == "REJECT":
            raise HTTPException(
                status_code=400,
                detail="Cannot submit a claim with REJECTED evidence.",
            )

    # If authorization header passed, ensure current_user is valid
    if current_user:
        if get_user_role(current_user) == "auditor_readonly":
            await log_audit_event(
                user_id=current_user["sub"],
                organisation_id=get_user_org_id(current_user),
                action="READONLY_ROLE_WRITE_DENIED",
                details=f"Read-only auditor '{current_user['sub']}' attempted to create a claim.",
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: Read-only auditors cannot create claims.",
            )
        effective_customer_id = current_user["sub"]
        effective_org_id = get_user_org_id(current_user)
        primary_id = cs_id
    elif is_prod:
        raise HTTPException(
            status_code=401,
            detail="Authentication required to create an insurance claim in production.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    else:
        # Development / test mode fallback for unauthenticated Phase 1 tests
        effective_customer_id = request.customer_id or "USR-100001"
        effective_org_id = DEFAULT_ORG_ID
        primary_id = cs_id if request.customer_id else f"DEMO-{uuid4().hex[:8].upper()}"

    damage_desc = request.damage_description
    if ev_record:
        cost_est = ev_record.get("cost_estimate") or {}
        tot = cost_est.get("total_estimated_inr", 0)
        if tot > 0 and "Verified AI Estimate" not in damage_desc:
            damage_desc += f" (Verified AI Estimate: INR {tot:,})"

    normalized_form = normalize_and_validate_motor_form(
        request.motor_claim_form,
        vehicle_type=request.vehicle_type,
        claimed_vehicle_type=request.claimed_vehicle_type,
    )
    if request.insurer_adjuster_data is not None and not is_privileged_reviewer(current_user):
        actor_id = (current_user or {}).get("sub") or "ANONYMOUS"
        await log_audit_event(
            user_id=actor_id,
            action="ACCESS_DENIED_GROUP_D_MASS_ASSIGNMENT",
            details=f"Non-privileged caller '{actor_id}' (role={get_user_role(current_user)}) attempted to set Group D adjuster fields on claim creation.",
            outcome="DENIED",
        )
        raise HTTPException(
            status_code=403,
            detail="Access denied: Adjuster-only fields (Group D) cannot be set in customer claim creation payloads.",
        )
    resolved_reg = request.claimed_registration or (
        request.policy_reference
        if request.policy_reference and not request.policy_reference.upper().startswith(("POL-", "MOT-", "CS-"))
        else None
    )

    record = ClaimRecord(
        id=primary_id,
        customer_id=effective_customer_id,
        organisation_id=effective_org_id,
        insurance_type="motor",
        policy_reference=request.policy_reference,
        claimed_registration=resolved_reg,
        insurer_name=request.insurer_name or "Bharat General Insurance",
        policy_type=request.policy_type or "Comprehensive Motor Policy",
        incident_location=request.incident_location,
        incident_date=request.incident_date,
        vehicle_type=request.vehicle_type,
        vehicle_make_model=request.vehicle_make_model,
        damage_description=damage_desc,
        people_involved=request.people_involved or "Policyholder (Driver)",
        injuries_reported=request.injuries_reported or "No physical injuries reported",
        detailed_statement=request.detailed_statement or "",
        transcript=request.transcript,
        status=ClaimStatus.CONFIRMED,
        customer_confirmation=True,
        motor_claim_form=normalized_form or MotorClaimFormDetails(),
        insurer_adjuster_data=(
            request.insurer_adjuster_data
            if (request.insurer_adjuster_data is not None and is_privileged_reviewer(current_user))
            else MotorAdjusterPlaceholders()
        ),
        is_demo=True,
        created_at=now,
        updated_at=now,
    )
    await insert_claim(record, conversation_turns=request.conversation_turns)

    # Bind linked_claim to evidence verification record
    if request.evidence_id and ev_record:
        cost_est = ev_record.get("cost_estimate") or {}
        linked_claim = {
            "claim_id": record.id,
            "evidence_id": request.evidence_id,
            "policy_number": record.policy_reference,
            "vehicle_registration": record.policy_reference,
            "vehicle_category": ev_record.get("claimed_vehicle_type", "four_wheeler"),
            "verification_decision": ev_record["decision"],
            "estimate_status": cost_est.get("estimate_status"),
            "total_estimated_inr": cost_est.get("total_estimated_inr", 0),
            "damage_count": ev_record.get("damage_count", 0),
            "claim_status": "APPROVED" if ev_record["decision"] == "PASS" else "UNDER_REVIEW",
            "created_at": now.isoformat(),
        }
        stage_results = dict(ev_record.get("stage_results") or {})
        stage_results["linked_claim"] = linked_claim
        await update_evidence_verification_record(
            verification_id=request.evidence_id,
            decision=ev_record["decision"],
            stage_results=stage_results,
            reasons=ev_record.get("reasons") or [],
        )

    await log_audit_event(
        user_id=effective_customer_id,
        organisation_id=effective_org_id,
        action="CLAIM_CREATED",
        details=f"Claim {record.id} created for policy {request.policy_reference} ({request.vehicle_type})",
        claim_id=record.id,
    )
    return ClaimCreateResponse(
        id=record.id,
        claim_id=cs_id,
        status=record.status,
        message=f"Claim {record.id} created successfully. This is a simulated claim – no real insurance claim has been filed.",
        is_demo=True,
    )


@router.get("/", response_model=ClaimListResponse)
async def list_claims(
    customer_id: Optional[str] = Query(None),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    List claims scoped strictly to the authenticated customer.
    Never exposes other customers' claims.
    """
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"

    if current_user:
        # Always scope strictly to verified org + role (claimants own only; staff org-wide; platform_admin global)
        caller_role = get_user_role(current_user)
        caller_org = get_user_org_id(current_user)
        claims = await get_all_claims(
            customer_id=current_user["sub"] if caller_role == "claimant" else None,
            org_id=caller_org,
            actor_id=current_user["sub"],
            actor_role=caller_role,
        )
    elif is_prod:
        raise HTTPException(
            status_code=401,
            detail="Authentication required to list claims.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    else:
        # Development / test mode: only return anonymous demo claims, never other users' data
        all_claims = await get_all_claims()
        claims = [c for c in all_claims if c.id.startswith("DEMO-")]

    masked_claims = [sanitize_claim_for_response(c, summary_mode=True) for c in claims]
    return ClaimListResponse(
        claims=masked_claims,
        total=len(masked_claims),
        is_demo=True,
    )


@router.get("/stats")
async def claim_stats(
    customer_id: Optional[str] = Query(None),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Dashboard statistics strictly scoped to org + role."""
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"

    if current_user:
        caller_role = get_user_role(current_user)
        caller_org = get_user_org_id(current_user)
        claims = await get_all_claims(
            customer_id=current_user["sub"] if caller_role == "claimant" else None,
            org_id=caller_org,
            actor_id=current_user["sub"],
            actor_role=caller_role,
        )
    elif is_prod:
        raise HTTPException(
            status_code=401,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    else:
        all_claims = await get_all_claims()
        claims = [c for c in all_claims if c.id.startswith("DEMO-")]

    total = len(claims)
    masked_recent = [sanitize_claim_for_response(c, summary_mode=True).model_dump() for c in claims[:6]]
    return {
        "total_claims": total,
        "recent_claims": masked_recent,
        "is_demo": True,
    }


@router.get("/{claim_id}", response_model=ClaimDetailResponse)
async def get_claim_detail(
    claim_id: str,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Retrieve a specific claim.
    Requires claim ownership verification (cross-customer access returns HTTP 403).
    """
    user_id = current_user.get("sub") if current_user else claim.customer_id
    raw_timeline = await get_timeline(claim_id)
    timeline = [
        TimelineEvent(
            timestamp=datetime.fromisoformat(e["timestamp"]) if isinstance(e["timestamp"], str) else e["timestamp"],
            title=e["title"],
            description=e["description"],
        )
        for e in raw_timeline
    ]
    evidence = await get_claim_evidence(claim_id, requesting_user_id=user_id)
    reports = await get_claim_reports(claim_id)
    submissions = await get_claim_insurer_submissions(claim_id)

    await log_audit_event(
        user_id=user_id,
        action="CLAIM_VIEWED",
        details=f"Customer accessed claim detail for {claim_id}",
        claim_id=claim_id,
    )

    return ClaimDetailResponse(
        claim=sanitize_claim_for_response(claim, summary_mode=False),
        timeline=timeline,
        evidence=evidence,
        reports=reports,
        insurer_submissions=submissions,
        is_demo=True,
    )


@router.put("/{claim_id}", response_model=ClaimRecord)
async def update_claim_details(
    claim_id: str,
    request: ClaimUpdateRequest,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Update or confirm claim details during customer review (Step 6 of product flow).
    Strictly verifies org-scoped write authorization (blocks auditor_readonly & cross-org callers).
    Enforces evidence verification decision checks (Sprint 1.8).
    """
    if current_user:
        await authorize_claim_access(claim, current_user, require_write=True)
    user_id = current_user.get("sub") if current_user else claim.customer_id

    # Sprint 1.8: Evidence Validation Gatekeeper for Claim Updates
    ev_record = None
    if request.evidence_id:
        ev_record = await get_evidence_verification_by_id(request.evidence_id)
        if not ev_record:
            raise HTTPException(
                status_code=404,
                detail=f"Evidence verification '{request.evidence_id}' not found.",
            )
        if ev_record["decision"] == "REJECT":
            raise HTTPException(
                status_code=400,
                detail="Cannot submit a claim with REJECTED evidence.",
            )

    valid_cols = {
        "policy_reference", "claimed_registration", "insurer_name", "policy_type",
        "incident_location", "incident_date", "vehicle_type", "vehicle_make_model",
        "damage_description", "people_involved", "injuries_reported",
        "detailed_statement", "customer_confirmation",
    }
    updates = {k: v for k, v in request.model_dump().items() if v is not None and k in valid_cols}
    if "customer_confirmation" in updates:
        updates["customer_confirmation"] = int(bool(updates["customer_confirmation"]))

    eff_vehicle_type = updates.get("vehicle_type") or claim.vehicle_type
    if request.motor_claim_form is not None:
        merged_form = _merge_motor_form(claim.motor_claim_form or MotorClaimFormDetails(), request.motor_claim_form)
        validated_form = normalize_and_validate_motor_form(
            merged_form,
            vehicle_type=eff_vehicle_type,
            claimed_vehicle_type=request.claimed_vehicle_type,
        )
        if validated_form is not None:
            updates["motor_claim_form_json"] = json.dumps(validated_form.model_dump(), ensure_ascii=False)
            # Sync supplemental summary columns cleanly if supplied
            if validated_form.driver_name and "people_involved" not in updates:
                updates["people_involved"] = (
                    f"{validated_form.driver_name} ({validated_form.driver_relationship or 'Driver'})"
                )
    if request.insurer_adjuster_data is not None:
        if not is_privileged_reviewer(current_user):
            await log_audit_event(
                user_id=user_id,
                claim_id=claim_id,
                action="ACCESS_DENIED_GROUP_D_MASS_ASSIGNMENT",
                details=f"Non-privileged caller '{user_id}' (role={get_user_role(current_user)}) attempted to modify Group D adjuster fields on claim '{claim_id}'.",
                outcome="DENIED",
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: Adjuster-only fields (Group D) cannot be modified via customer claim updates.",
            )
        updates["adjuster_assessment_json"] = json.dumps(
            request.insurer_adjuster_data.model_dump(), ensure_ascii=False
        )

    if request.evidence_id and ev_record:
        cost_est = ev_record.get("cost_estimate") or {}
        tot = cost_est.get("total_estimated_inr", 0)
        if tot > 0 and updates.get("damage_description"):
            if "Verified AI Estimate" not in updates["damage_description"]:
                updates["damage_description"] += f" (Verified AI Estimate: INR {tot:,})"

        now_iso = datetime.now(timezone.utc).isoformat()
        linked_claim = {
            "claim_id": claim_id,
            "evidence_id": request.evidence_id,
            "policy_number": updates.get("policy_reference") or claim.policy_reference,
            "vehicle_registration": updates.get("policy_reference") or claim.policy_reference,
            "vehicle_category": ev_record.get("claimed_vehicle_type", "four_wheeler"),
            "verification_decision": ev_record["decision"],
            "estimate_status": cost_est.get("estimate_status"),
            "total_estimated_inr": tot,
            "damage_count": ev_record.get("damage_count", 0),
            "claim_status": "APPROVED" if ev_record["decision"] == "PASS" else "UNDER_REVIEW",
            "created_at": now_iso,
        }
        stage_results = dict(ev_record.get("stage_results") or {})
        stage_results["linked_claim"] = linked_claim
        await update_evidence_verification_record(
            verification_id=request.evidence_id,
            decision=ev_record["decision"],
            stage_results=stage_results,
            reasons=ev_record.get("reasons") or [],
        )

    updated = await update_claim_record(claim_id, updates)
    await add_timeline_event(
        claim_id=claim_id,
        title="Customer Review & Confirmation Updated",
        description="Customer reviewed and updated claim details and evidence findings.",
        status="confirmed",
    )
    audit_fields = [k for k in updates.keys() if k not in ("motor_claim_form_json", "adjuster_assessment_json")]
    if "motor_claim_form_json" in updates and updated and updated.motor_claim_form:
        pii_note = []
        if updated.motor_claim_form.bank_account_number:
            pii_note.append(f"bank={mask_pii_value(updated.motor_claim_form.bank_account_number, 4)}")
        if updated.motor_claim_form.driver_license_number:
            pii_note.append(f"dl={mask_pii_value(updated.motor_claim_form.driver_license_number, 4)}")
        audit_fields.append(f"motor_claim_form({', '.join(pii_note) if pii_note else 'updated'})")
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="CLAIM_UPDATED",
        details=f"Customer updated fields: {', '.join(audit_fields)}",
    )
    return sanitize_claim_for_response(updated, summary_mode=False) if updated else updated


@router.put("/{claim_id}/adjuster-assessment", response_model=ClaimRecord)
async def update_adjuster_assessment_endpoint(
    claim_id: str,
    request: AdjusterAssessmentUpdateRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """
    Group D — Insurer Policy Master, External Registry Hooks & Licensed Surveyor Assessment.
    Adjuster/Dossier portal only; strictly restricted to org-scoped adjuster/surveyor/reviewer/admin roles.
    """
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)
    user_id = current_user.get("sub", "ADJUSTER")
    current_adj = claim.insurer_adjuster_data or MotorAdjusterPlaceholders()
    new_adj = MotorAdjusterPlaceholders(
        insurer_policy_master=request.insurer_policy_master or current_adj.insurer_policy_master,
        external_registry_checks=request.external_registry_checks or current_adj.external_registry_checks,
        surveyor_assessment=request.surveyor_assessment or current_adj.surveyor_assessment,
    )
    updated = await update_claim_record(
        claim_id,
        {"adjuster_assessment_json": json.dumps(new_adj.model_dump(), ensure_ascii=False)},
    )
    await add_timeline_event(
        claim_id=claim_id,
        title="Adjuster & Surveyor Assessment Updated",
        description="Insurer policy master / surveyor assessment metadata updated in adjuster portal.",
        status="confirmed",
    )
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="ADJUSTER_ASSESSMENT_UPDATED",
        details=f"Adjuster updated Group D assessment for claim {claim_id}",
    )
    return sanitize_claim_for_response(updated, summary_mode=False) if updated else updated


@router.delete("/{claim_id}")
async def delete_claim_endpoint(
    claim_id: str,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Sprint 1.2: Secure Claim Deletion Endpoint.
    Strictly verifies org-scoped write authorization (403 for unauthorized users or auditor_readonly).
    Cascades deletion to claim_fields, evidence_assets, evidence_checks, reports, timeline_events, insurer_submissions.
    Preserves audit_logs for immutable compliance history.
    """
    if current_user:
        await authorize_claim_access(claim, current_user, require_write=True)
    user_id = current_user.get("sub") if current_user else claim.customer_id
    success = await delete_claim_record(claim_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="CLAIM_DELETED",
        details=f"Customer {user_id} deleted claim {claim_id} and all cascaded evidence and reports.",
        resource_type="claim",
        resource_id=claim_id,
        outcome="SUCCESS",
    )
    return {
        "status": "success",
        "message": f"Claim {claim_id} and all associated records have been permanently deleted.",
        "claim_id": claim_id,
    }


@router.post("/{claim_id}/report")
async def generate_claim_report_endpoint(
    claim_id: str,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Generate the 9-Section Professional Insurance Claim Dossier, Layer 1 Canonical Schema JSON,
    and binary PDF report (Step 7 of product flow).
    Enforces org-scoped write authorization.
    """
    if current_user:
        await authorize_claim_access(claim, current_user, require_write=True)
    user_id = current_user.get("sub") if current_user else claim.customer_id
    report_data = await generate_claim_dossier_and_report(claim_id, requesting_user_id=user_id)
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="REPORT_GENERATED",
        details=f"Generated dossier report version {report_data.get('version', '1.0')} for claim {claim_id}",
    )
    return report_data


@router.get("/{claim_id}/report")
async def get_latest_claim_report(
    claim_id: str,
    version: Optional[str] = Query(None),
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Retrieve the generated 9-Section Dossier & Canonical Schema JSON. Enforces claim ownership."""
    user_id = current_user.get("sub") if current_user else claim.customer_id
    reports = await get_claim_reports(claim_id)
    if not reports:
        return await generate_claim_dossier_and_report(claim_id, requesting_user_id=user_id)

    if version:
        for r in reports:
            if r["version"] == version:
                return r
    return reports[0]


@router.post("/{claim_id}/media-ticket")
async def create_claim_media_ticket(
    claim_id: str,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Issue an ephemeral (60-second) HMAC-signed media ticket for safe media and report downloads.
    Strictly verifies that the caller owns the claim.
    """
    user_id = current_user.get("sub") if current_user else claim.customer_id
    ticket = create_media_ticket(customer_id=user_id, claim_id=claim_id, expires_in=60)
    return {
        "ticket": ticket,
        "claim_id": claim_id,
        "expires_in": 60,
    }


@router.get("/{claim_id}/report/pdf")
async def download_claim_report_pdf(
    claim_id: str,
    version: Optional[str] = Query(None),
    ticket: Optional[str] = Query(None, description="Ephemeral media ticket"),
    authorization: Optional[str] = Header(None),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Download the binary PDF report for the 9-Section Dossier. Enforces claim ownership."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    if ticket:
        ticket_data = verify_media_ticket(ticket, claim_id)
        user_id = ticket_data.get("sub", "")
        if claim.customer_id != user_id and not (claim.is_demo and user_id == "USR-100001"):
            raise HTTPException(status_code=403, detail="Access denied: Media ticket customer mismatch.")
    else:
        authorized_claim = await get_authorized_claim_or_demo(claim_id, current_user)
        user_id = current_user.get("sub") if current_user else authorized_claim.customer_id

    report = await get_latest_claim_report(claim_id, version=version, claim=claim, current_user=current_user)
    pdf_bytes: Optional[bytes] = None
    if report.get("storage_bucket") and report.get("storage_key"):
        from ..storage import get_storage_service

        try:
            pdf_bytes = await get_storage_service().get_object_bytes(
                report["storage_bucket"],
                report["storage_key"],
                version_id=report.get("object_version_id"),
            )
        except Exception:
            pdf_bytes = None
    if pdf_bytes is None:
        raw_path = str(report.get("pdf_storage_path") or "")
        pdf_path = Path(raw_path) if raw_path and not raw_path.startswith("s3://") else None
        if pdf_path and pdf_path.exists():
            pdf_bytes = pdf_path.read_bytes()
        else:
            from ..models import ProfessionalClaimDossier
            dossier_obj = ProfessionalClaimDossier(**report["dossier"])
            pdf_bytes = render_dossier_pdf_bytes(dossier_obj)

    filename = f"ClaimSathi_Dossier_{claim_id}_v{report['version']}.pdf"
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="REPORT_DOWNLOADED",
        details=f"Downloaded official English PDF dossier report for claim {claim_id}",
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
        },
    )


@router.get("/{claim_id}/report/localized")
async def download_claim_report_localized(
    claim_id: str,
    lang: str = Query("en", description="Preferred report language: en, kn, te, hi, ta"),
    download: bool = Query(False, description="Force attachment download if true"),
    version: Optional[str] = Query(None),
    ticket: Optional[str] = Query(None, description="Ephemeral media ticket"),
    authorization: Optional[str] = Header(None),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Render or download the 9-Section Claim Dossier in the customer's preferred language.
    Enforces claim ownership.
    """
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    if ticket:
        ticket_data = verify_media_ticket(ticket, claim_id)
        user_id = ticket_data.get("sub", "")
        if claim.customer_id != user_id and not (claim.is_demo and user_id == "USR-100001"):
            raise HTTPException(status_code=403, detail="Access denied: Media ticket customer mismatch.")
    else:
        authorized_claim = await get_authorized_claim_or_demo(claim_id, current_user)
        user_id = current_user.get("sub") if current_user else authorized_claim.customer_id

    report = await get_latest_claim_report(claim_id, version=version, claim=claim, current_user=current_user)
    from ..i18n import assert_language_enabled
    from ..models import ProfessionalClaimDossier

    norm_lang = assert_language_enabled(lang, allow_auto=False)
    dossier_obj = ProfessionalClaimDossier(**report["dossier"])
    html_str = render_localized_dossier_html(dossier_obj, lang=norm_lang)
    code = norm_lang.split("-")[0].lower()
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-cache, no-store, must-revalidate",
        "Content-Security-Policy": (
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none';"
        ),
    }
    if download:
        headers["Content-Disposition"] = f'attachment; filename="ClaimSathi_Dossier_{claim_id}_{code.upper()}.html"'
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="REPORT_DOWNLOADED",
        details=f"Downloaded localized ({code}) dossier report for claim {claim_id}",
    )
    return Response(
        content=html_str.encode("utf-8"),
        media_type="text/html; charset=utf-8",
        headers=headers,
    )


@router.get("/{claim_id}/report/json")
async def download_claim_canonical_json(
    claim_id: str,
    version: Optional[str] = Query(None),
    ticket: Optional[str] = Query(None, description="Ephemeral media ticket"),
    authorization: Optional[str] = Header(None),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Download Layer 1 — ClaimSathi Canonical Schema JSON. Enforces claim ownership."""
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    if ticket:
        ticket_data = verify_media_ticket(ticket, claim_id)
        user_id = ticket_data.get("sub", "")
        if claim.customer_id != user_id and not (claim.is_demo and user_id == "USR-100001"):
            raise HTTPException(status_code=403, detail="Access denied: Media ticket customer mismatch.")
    else:
        authorized_claim = await get_authorized_claim_or_demo(claim_id, current_user)
        user_id = current_user.get("sub") if current_user else authorized_claim.customer_id

    report = await get_latest_claim_report(claim_id, version=version, claim=claim, current_user=current_user)
    from ..dossier_pdfa import serialize_canonical_dossier_bytes

    raw_json = report.get("canonical_json_raw")
    canonical_bytes = (
        raw_json.encode("utf-8")
        if isinstance(raw_json, str) and raw_json
        else serialize_canonical_dossier_bytes(report["canonical_schema"])
    )
    filename = f"ClaimSathi_Canonical_{claim_id}_v{report['version']}.json"
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="REPORT_DOWNLOADED",
        details=f"Downloaded canonical JSON schema for claim {claim_id}",
    )
    return Response(
        content=canonical_bytes,
        media_type="application/json",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
        },
    )


async def _resolve_certificate_pack_response(
    *,
    claim_id: str,
    version: Optional[str],
    ticket: Optional[str],
    current_user: Optional[Dict[str, Any]],
    output_format: str,
) -> Response:
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    if ticket:
        ticket_data = verify_media_ticket(ticket, claim_id)
        user_id = ticket_data.get("sub", "")
        if claim.customer_id != user_id and not (claim.is_demo and user_id == "USR-100001"):
            raise HTTPException(status_code=403, detail="Access denied: Media ticket customer mismatch.")
    else:
        authorized_claim = await get_authorized_claim_or_demo(claim_id, current_user)
        user_id = current_user.get("sub") if current_user else authorized_claim.customer_id

    report = await get_latest_claim_report(claim_id, version=version, claim=claim, current_user=current_user)
    raw_hash_json = report.get("cert_pack_hash_report_json")
    if raw_hash_json:
        hash_report = json.loads(raw_hash_json)
    else:
        # Backfill cleanly for legacy reports generated prior to S3.3
        from ..dossier_cert_pack import build_bsa_section_63_4_hash_report
        from ..ledger import get_claim_ledger_events, get_latest_ledger_head

        ev_list = await get_claim_evidence(claim_id, requesting_user_id=user_id)
        ledger_events = await get_claim_ledger_events(claim_id)
        ledger_head = await get_latest_ledger_head()
        user_prof = await get_user_profile(claim.customer_id)
        hash_report = build_bsa_section_63_4_hash_report(
            claim_id=claim.id,
            organisation_id=claim.organisation_id,
            customer_id=claim.customer_id,
            customer_name=user_prof.name if user_prof else claim.customer_id,
            policy_reference=claim.policy_reference,
            report_id=report["report_id"],
            dossier_version=report["version"],
            dossier_pdf_sha256=report.get("pdf_sha256") or "",
            canonical_json_sha256=report.get("canonical_sha256") or "",
            evidence_assets=[e.model_dump() for e in ev_list],
            ledger_events=ledger_events,
            ledger_head=ledger_head,
            storage_region=get_settings().get_effective_s3_region(),
            generated_at=report.get("generated_at"),
        )

    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        action="CERTIFICATE_PACK_DOWNLOADED",
        details=f"Downloaded draft BSA Section 63(4) certificate pack ({output_format}) for claim {claim_id}",
    )

    if output_format.lower() == "pdf":
        from ..dossier_cert_pack import render_bsa_section_63_4_pdf_bytes
        from ..storage import get_storage_service

        pdf_bytes: Optional[bytes] = None
        if report.get("storage_bucket") and report.get("cert_pack_pdf_storage_key"):
            try:
                pdf_bytes = await get_storage_service().get_object_bytes(
                    report["storage_bucket"],
                    report["cert_pack_pdf_storage_key"],
                )
            except Exception:
                pdf_bytes = None
        if pdf_bytes is None:
            pdf_bytes = render_bsa_section_63_4_pdf_bytes(hash_report)
        filename = f"ClaimSathi_BSA_Sec63_4_DRAFT_{claim_id}_v{report['version']}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, no-cache, no-store, must-revalidate",
            },
        )

    payload = {
        **hash_report,
        "pdf_download_url": f"/api/claims/{claim_id}/certificate-pack?format=pdf&version={report['version']}",
        "cert_pack_pdf_sha256": report.get("cert_pack_pdf_sha256"),
    }
    return Response(
        content=json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8"),
        media_type="application/json",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
        },
    )


@router.get("/{claim_id}/certificate-pack")
async def get_claim_certificate_pack(
    claim_id: str,
    format: str = Query("json", pattern="^(json|pdf)$", description="Output format: json or pdf"),
    version: Optional[str] = Query(None),
    ticket: Optional[str] = Query(None, description="Ephemeral media ticket"),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Retrieve Draft BSA Section 63(4) Evidence Certificate Pack (JSON hash report or PDF). Enforces RBAC."""
    return await _resolve_certificate_pack_response(
        claim_id=claim_id,
        version=version,
        ticket=ticket,
        current_user=current_user,
        output_format=format,
    )


@router.get("/{claim_id}/certificate-pack/pdf")
async def download_claim_certificate_pack_pdf(
    claim_id: str,
    version: Optional[str] = Query(None),
    ticket: Optional[str] = Query(None, description="Ephemeral media ticket"),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Download Draft BSA Section 63(4) Certificate Pack PDF directly. Enforces RBAC."""
    return await _resolve_certificate_pack_response(
        claim_id=claim_id,
        version=version,
        ticket=ticket,
        current_user=current_user,
        output_format="pdf",
    )


@router.get("/{claim_id}/export-bundle")
async def export_claim_dossier_bundle_zip(
    claim_id: str,
    version: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """One-click export ZIP containing signed PDF/A-3B dossier, canonical JSON & BSA Sec 63(4) cert pack [S5.1]."""
    import hashlib
    import io
    import zipfile

    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=False)

    reports = await get_claim_reports(claim_id)
    if not reports:
        await generate_claim_dossier_and_report(claim_id, requesting_user_id=current_user.get("sub"))
        reports = await get_claim_reports(claim_id)

    report = reports[0]
    if version:
        matched = [r for r in reports if str(r.get("version")) == str(version)]
        if not matched:
            raise HTTPException(status_code=404, detail=f"Report version '{version}' not found.")
        report = matched[0]

    ver_str = str(report.get("version") or "1.0")
    report_id = str(report.get("report_id") or f"RPT-{claim_id}-V1")

    from ..dossier_cert_pack import build_bsa_section_63_4_hash_report, render_bsa_section_63_4_pdf_bytes
    from ..dossier_pdfa import build_signed_dossier_pdfa3, serialize_canonical_dossier_bytes
    from ..ledger import get_claim_ledger_events, get_latest_ledger_head
    from ..models import ProfessionalClaimDossier
    from ..storage import get_storage_service

    raw_json = report.get("canonical_json_raw")
    canonical_bytes = (
        raw_json.encode("utf-8")
        if isinstance(raw_json, str) and raw_json
        else serialize_canonical_dossier_bytes(report.get("canonical_schema") or {})
    )

    dossier_obj = ProfessionalClaimDossier(**report["dossier"])
    pdf_bytes: Optional[bytes] = None
    if report.get("storage_bucket") and report.get("storage_key"):
        try:
            pdf_bytes = await get_storage_service().get_object_bytes(
                report["storage_bucket"],
                report["storage_key"],
                version_id=report.get("object_version_id"),
            )
        except Exception:
            pdf_bytes = None
    if pdf_bytes is None:
        raw_path = str(report.get("pdf_storage_path") or "")
        pdf_path = Path(raw_path) if raw_path and not raw_path.startswith("s3://") else None
        if pdf_path and pdf_path.exists():
            pdf_bytes = pdf_path.read_bytes()
        else:
            artifact = build_signed_dossier_pdfa3(
                dossier_obj,
                canonical_bytes,
                report_id=report_id,
                version=ver_str,
            )
            pdf_bytes = artifact.pdf_bytes

    raw_hash_json = report.get("cert_pack_hash_report_json")
    if raw_hash_json:
        cert_report = json.loads(raw_hash_json)
    else:
        ev_list = await get_claim_evidence(claim_id, requesting_user_id=claim.customer_id)
        ledger_events = await get_claim_ledger_events(claim_id)
        ledger_head = await get_latest_ledger_head()
        user_prof = await get_user_profile(claim.customer_id)
        cert_report = build_bsa_section_63_4_hash_report(
            claim_id=claim.id,
            organisation_id=claim.organisation_id,
            customer_id=claim.customer_id,
            customer_name=user_prof.name if user_prof else claim.customer_id,
            policy_reference=claim.policy_reference,
            report_id=report_id,
            dossier_version=ver_str,
            dossier_pdf_sha256=report.get("pdf_sha256") or hashlib.sha256(pdf_bytes).hexdigest(),
            canonical_json_sha256=report.get("canonical_sha256") or hashlib.sha256(canonical_bytes).hexdigest(),
            evidence_assets=[e.model_dump() for e in ev_list],
            ledger_events=ledger_events,
            ledger_head=ledger_head,
            storage_region=get_settings().get_effective_s3_region(),
            generated_at=report.get("generated_at"),
        )

    cert_json_bytes = json.dumps(cert_report, indent=2, ensure_ascii=False).encode("utf-8")
    cert_pdf_bytes: Optional[bytes] = None
    if report.get("storage_bucket") and report.get("cert_pack_pdf_storage_key"):
        try:
            cert_pdf_bytes = await get_storage_service().get_object_bytes(
                report["storage_bucket"],
                report["cert_pack_pdf_storage_key"],
            )
        except Exception:
            cert_pdf_bytes = None
    if cert_pdf_bytes is None:
        cert_pdf_bytes = render_bsa_section_63_4_pdf_bytes(cert_report)

    # Include safe plain-text tenant branding metadata in manifest (no raw HTML/CSS)
    branding_meta: Dict[str, Any] = {}
    try:
        from ..database import get_db_conn

        async with get_db_conn() as conn:
            org_row = await conn.fetchrow(
                "SELECT display_name, name, brand_primary_hex, support_footer_text FROM organisations WHERE id = $1",
                claim.organisation_id,
            )
            if org_row:
                branding_meta = {
                    "display_name": org_row["display_name"] or org_row["name"],
                    "brand_primary_hex": org_row["brand_primary_hex"] or "#2563EB",
                    "support_footer_text": org_row["support_footer_text"],
                }
    except Exception:
        branding_meta = {}

    pdf_name = f"ClaimSathi_Dossier_{claim_id}_v{ver_str}.pdf"
    json_name = "canonical_claim.json"
    cert_pdf_name = f"BSA_Sec63_4_Certificate_Pack_{claim_id}_v{ver_str}.pdf"
    cert_json_name = f"BSA_Sec63_4_Hash_Report_{claim_id}_v{ver_str}.json"

    manifest = {
        "claim_id": claim_id,
        "report_id": report_id,
        "organisation_id": claim.organisation_id,
        "report_version": ver_str,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "branding": branding_meta,
        "files": {
            pdf_name: hashlib.sha256(pdf_bytes).hexdigest(),
            json_name: hashlib.sha256(canonical_bytes).hexdigest(),
            cert_pdf_name: hashlib.sha256(cert_pdf_bytes).hexdigest(),
            cert_json_name: hashlib.sha256(cert_json_bytes).hexdigest(),
        },
    }

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(pdf_name, pdf_bytes)
        zf.writestr(json_name, canonical_bytes)
        zf.writestr(cert_pdf_name, cert_pdf_bytes)
        zf.writestr(cert_json_name, cert_json_bytes)
        zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8"))

    bundle_bytes = zbuf.getvalue()
    await log_audit_event(
        user_id=current_user.get("sub", "UNKNOWN"),
        organisation_id=claim.organisation_id,
        claim_id=claim_id,
        action="DOSSIER_BUNDLE_EXPORTED",
        details=f"Exported signed PDF/A-3B + JSON + BSA Sec 63(4) ZIP bundle ({len(bundle_bytes)} bytes) for {claim_id}.",
        resource_type="claim",
        resource_id=claim_id,
        outcome="SUCCESS",
    )
    return Response(
        content=bundle_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="ClaimSathi_Bundle_{claim_id}_v{ver_str}.zip"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
        },
    )


@router.post("/{claim_id}/submit-insurer", response_model=InsurerSubmissionResponse)
async def submit_claim_to_mock_insurer(
    claim_id: str,
    request: InsurerSubmissionRequest,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Phase 7 — Simulated Insurer Integration Gateway (Pages 10–11 of PDF).
    Enforces claim ownership before submission to carrier adapter.
    """
    if current_user:
        await authorize_claim_access(claim, current_user, require_write=True)
    user_id = current_user.get("sub") if current_user else claim.customer_id
    result = await submit_to_mock_insurer_gateway(
        claim_id=claim_id,
        recipient=request.recipient,
        requesting_user_id=user_id,
        actor_role=get_user_role(current_user) if current_user else "claimant",
    )
    await log_audit_event(
        user_id=user_id,
        organisation_id=claim.organisation_id,
        claim_id=claim_id,
        action="INSURER_SUBMISSION",
        details=f"Claim {claim_id} submitted to mock insurer {request.recipient} with ref {result.get('insurer_claim_reference')}",
    )
    return result


class ClaimTransitionRequest(BaseModel):
    target_state: str = Field(..., min_length=1, max_length=64)
    reason: str = Field(default="", max_length=500)
    expected_current_state: Optional[str] = Field(default=None, max_length=64)


class AsyncOutboxSubmitRequest(BaseModel):
    recipient: str = Field(default="DEMO_INSURER_A", max_length=64)
    idempotency_key: Optional[str] = Field(default=None, max_length=160)
    max_attempts: int = Field(default=5, ge=1, le=10)


@v1_claims_router.post("/{claim_id}/transition")
async def transition_claim_state_endpoint(
    claim_id: str,
    payload: ClaimTransitionRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Explicit state machine transition endpoint enforcing role & reason checks [S2.5]."""
    from ..claims.state_machine import (
        ClaimNotFoundError,
        InvalidStateTransitionError,
        OptimisticLockError,
        UnauthorizedStateTransitionError,
        transition_claim_status,
    )
    from ..database import get_db_tx

    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    actor_id = current_user["sub"]
    actor_role = get_user_role(current_user)

    try:
        async with get_db_tx() as conn:
            res = await transition_claim_status(
                conn,
                claim_id,
                payload.target_state,
                actor_id=actor_id,
                actor_role=actor_role,
                reason=payload.reason,
                expected_current_state=payload.expected_current_state,
            )
    except ClaimNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except UnauthorizedStateTransitionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except OptimisticLockError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except InvalidStateTransitionError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return res


@v1_claims_router.post("/{claim_id}/submit-insurer", status_code=202)
async def enqueue_claim_submission_v1(
    claim_id: str,
    payload: AsyncOutboxSubmitRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    Transactional Outbox enqueue endpoint (`202 Accepted`) [S2.6]:
    Validates Canonical Dossier v1.0.0 and atomically transitions claim to
    `queued_for_submission` + inserts an `outbox_events` row in ONE transaction.
    """
    from ..claims.state_machine import (
        InvalidStateTransitionError,
        UnauthorizedStateTransitionError,
    )
    from ..integrations import UnknownInsurerAdapterError
    from ..integrations.outbox import enqueue_claim_submission_outbox
    from ..schemas import CanonicalSchemaValidationError

    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    actor_id = current_user["sub"]
    actor_role = get_user_role(current_user)

    reports = await get_claim_reports(claim_id)
    if not reports:
        latest_report = await generate_claim_dossier_and_report(claim_id, requesting_user_id=actor_id)
    else:
        latest_report = reports[0]

    canonical_dict = dict(latest_report["canonical_schema"])
    canonical_dict.setdefault("schema_version", "1.0.0")
    idem_key = (payload.idempotency_key or "").strip() or (
        f"v1:{claim_id}:{payload.recipient}:{latest_report['report_id']}"
    )

    try:
        outbox_row, created_now = await enqueue_claim_submission_outbox(
            claim_id=claim_id,
            organisation_id=claim.organisation_id,
            recipient_adapter=payload.recipient,
            canonical_payload=canonical_dict,
            idempotency_key=idem_key,
            actor_id=actor_id,
            actor_role=actor_role,
            max_attempts=payload.max_attempts,
        )
    except UnknownInsurerAdapterError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except CanonicalSchemaValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except UnauthorizedStateTransitionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except InvalidStateTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {
        "outbox_id": outbox_row["outbox_id"],
        "claim_id": claim_id,
        "status": ClaimStatus.QUEUED_FOR_SUBMISSION.value,
        "outbox_status": outbox_row["status"],
        "recipient_adapter": outbox_row["recipient_adapter"],
        "idempotency_key": outbox_row["idempotency_key"],
        "created_now": created_now,
    }


@router.post("/{claim_id}/consents", status_code=201)
async def create_claim_consent_endpoint(
    claim_id: str,
    payload: Optional[Dict[str, Any]] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Record a ledger-backed consent event (`evidence_ledger`) with notice hash & language [S3.10]."""
    from ..i18n import get_privacy_notice
    from ..ledger import append_ledger_event
    from ..models import ClaimConsentCreateRequest

    req = ClaimConsentCreateRequest(**(payload or {}))
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    notice = get_privacy_notice(req.language)
    shown_hash = (req.shown_or_played_hash or notice["sha256"]).lower()
    consent_id = f"CNS-{uuid4().hex[:8].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    actor_id = current_user["sub"]

    entry = await append_ledger_event(
        organisation_id=claim.organisation_id,
        claim_id=claim.id,
        event_type="consent_recorded",
        actor_id=actor_id,
        payload={
            "consent_id": consent_id,
            "consent_type": req.consent_type,
            "shown_or_played_hash": shown_hash,
            "language": notice["language"],
            "privacy_notice_version": notice["privacy_notice_version"],
            "timestamp": now_iso,
            "otp_reference": req.otp_reference,
            "withdrawn": False,
        },
    )
    return {
        "consent_id": consent_id,
        "claim_id": claim.id,
        "consent_type": req.consent_type,
        "language": notice["language"],
        "privacy_notice_version": notice["privacy_notice_version"],
        "shown_or_played_hash": shown_hash,
        "otp_reference": req.otp_reference,
        "withdrawn": False,
        "timestamp": now_iso,
        "ledger_entry_seq": int(entry["seq"]),
    }


@router.post("/{claim_id}/consents/{consent_id}/withdraw")
async def withdraw_claim_consent_endpoint(
    claim_id: str,
    consent_id: str,
    payload: Optional[Dict[str, Any]] = None,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Symmetrical 1-click consent withdrawal appending immutable `consent_withdrawn` event [S3.10]."""
    from ..database import get_db_tx
    from ..ledger import append_ledger_event
    from ..models import ClaimConsentWithdrawRequest

    req = ClaimConsentWithdrawRequest(**(payload or {}))
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            """
            SELECT payload_canonical_json
            FROM evidence_ledger
            WHERE claim_id = $1
              AND event_type = 'consent_recorded'
              AND payload_canonical_json->>'consent_id' = $2
            ORDER BY seq DESC
            LIMIT 1
            """,
            claim.id,
            consent_id,
        )
    if not row:
        raise HTTPException(status_code=404, detail=f"Consent '{consent_id}' not found for claim '{claim_id}'.")

    raw_p = row["payload_canonical_json"]
    orig_payload = json.loads(raw_p) if isinstance(raw_p, str) else dict(raw_p or {})
    now_iso = datetime.now(timezone.utc).isoformat()
    actor_id = current_user["sub"]

    entry = await append_ledger_event(
        organisation_id=claim.organisation_id,
        claim_id=claim.id,
        event_type="consent_withdrawn",
        actor_id=actor_id,
        payload={
            "consent_id": consent_id,
            "consent_type": orig_payload.get("consent_type") or "dpdp_intake",
            "shown_or_played_hash": orig_payload.get("shown_or_played_hash"),
            "language": orig_payload.get("language") or "en-IN",
            "privacy_notice_version": orig_payload.get("privacy_notice_version") or "dpdp-v1.0",
            "timestamp": now_iso,
            "otp_reference": orig_payload.get("otp_reference"),
            "withdrawn": True,
            "withdrawal_reason": req.withdrawal_reason,
        },
    )
    return {
        "consent_id": consent_id,
        "claim_id": claim.id,
        "consent_type": orig_payload.get("consent_type") or "dpdp_intake",
        "language": orig_payload.get("language") or "en-IN",
        "withdrawn": True,
        "withdrawn_at": now_iso,
        "withdrawal_reason": req.withdrawal_reason,
        "ledger_entry_seq": int(entry["seq"]),
    }


@router.get("/{claim_id}/consents")
async def get_claim_consents_endpoint(
    claim_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Retrieve complete ledger-backed consent & withdrawal timeline in 1 SQL query [S3.10]."""
    from ..database import get_db_tx

    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=False)

    async with get_db_tx() as conn:
        rows = await conn.fetch(
            """
            SELECT seq, entry_id, event_type, actor_id, payload_canonical_json,
                   payload_sha256, entry_hash, recorded_at
            FROM evidence_ledger
            WHERE claim_id = $1
              AND event_type IN ('consent_recorded', 'consent_withdrawn')
            ORDER BY seq ASC
            """,
            claim.id,
        )

    events: List[Dict[str, Any]] = []
    by_consent: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        raw_p = r["payload_canonical_json"]
        p = json.loads(raw_p) if isinstance(raw_p, str) else dict(raw_p or {})
        ev_type = r["event_type"]
        cid = str(p.get("consent_id") or r["entry_id"])
        rec_ts = r["recorded_at"].isoformat() if hasattr(r["recorded_at"], "isoformat") else str(r["recorded_at"])
        ev_obj = {
            "seq": int(r["seq"]),
            "entry_id": str(r["entry_id"]),
            "event_type": ev_type,
            "actor_id": r["actor_id"],
            "payload": p,
            "payload_sha256": str(r["payload_sha256"]).strip(),
            "entry_hash": str(r["entry_hash"]).strip(),
            "recorded_at": rec_ts,
        }
        events.append(ev_obj)
        if ev_type == "consent_recorded":
            by_consent[cid] = {
                "consent_id": cid,
                "consent_type": p.get("consent_type") or "dpdp_intake",
                "language": p.get("language") or "en-IN",
                "privacy_notice_version": p.get("privacy_notice_version") or "dpdp-v1.0",
                "shown_or_played_hash": p.get("shown_or_played_hash"),
                "otp_reference": p.get("otp_reference"),
                "granted_at": p.get("timestamp") or rec_ts,
                "withdrawn": False,
                "withdrawn_at": None,
                "withdrawal_reason": None,
                "ledger_seq_granted": int(r["seq"]),
                "ledger_seq_withdrawn": None,
            }
        elif ev_type == "consent_withdrawn":
            cur = by_consent.get(cid) or {
                "consent_id": cid,
                "consent_type": p.get("consent_type") or "dpdp_intake",
                "language": p.get("language") or "en-IN",
                "privacy_notice_version": p.get("privacy_notice_version") or "dpdp-v1.0",
                "shown_or_played_hash": p.get("shown_or_played_hash"),
                "otp_reference": p.get("otp_reference"),
                "granted_at": None,
                "ledger_seq_granted": None,
            }
            cur["withdrawn"] = True
            cur["withdrawn_at"] = p.get("timestamp") or rec_ts
            cur["withdrawal_reason"] = p.get("withdrawal_reason")
            cur["ledger_seq_withdrawn"] = int(r["seq"])
            by_consent[cid] = cur

    return {
        "claim_id": claim.id,
        "query_count": 1,
        "total_events": len(events),
        "consents": list(by_consent.values()),
        "events": events,
    }
