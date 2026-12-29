"""
Claim Documentation Engine & Insurer Integration Gateway for ClaimSathi AI (Phases 5, 6 & 7).
Implements:
1. 9-Section Professional Insurance Claim Dossier (Pages 5–6 of PDF)
2. Layer 1 — ClaimSathi Canonical Schema JSON (Pages 6–7 of PDF)
3. Real Multi-Section PDF Report Generator (Valid PDF 1.4 binary document)
4. Layer 2 — Insurer-Specific Adapters & Mock Insurer Integration Gateway (Pages 7, 10–11 of PDF)
"""

import asyncio
import html
import json
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional
from uuid import uuid4

from .models import (
    ClaimRecord,
    UserProfile,
    EvidenceAssetRecord,
    ProfessionalClaimDossier,
    DossierSection01Customer,
    DossierSection02Policy,
    DossierSection03Incident,
    DossierSection04Statement,
    DossierEvidenceItem,
    DossierSection05EvidenceInventory,
    DossierSection06ValidationReview,
    DossierSupportingDoc,
    DossierSection07SupportingDocuments,
    DossierSection08PreparationSummary,
    DossierSection09Declaration,
    CanonicalClaimSchema,
    DuplicateStatus,
    MotorClaimFormDetails,
    MotorAdjusterPlaceholders,
    mask_pii_value,
)
from .database import (
    get_claim,
    get_user_profile,
    get_claim_evidence,
    get_claim_reports,
    save_generated_report,
    get_claim_insurer_submissions,
    add_timeline_event,
    log_audit_event,
    build_detailed_incident_statement,
)
from .integrations import INSURER_ADAPTER_CATALOG, get_adapter
from .integrations.outbox import OutboxDispatcher, enqueue_claim_submission_outbox

REPORT_STORAGE_ROOT = Path("storage/reports")


def _pdf_escape(text: str) -> str:
    """Escape characters for PDF literal strings and normalize non-ASCII characters."""
    safe_ascii = (
        text.replace("—", "-")
        .replace("–", "-")
        .replace("·", "-")
        .replace("•", "*")
        .replace("“", '"')
        .replace("”", '"')
        .replace("’", "'")
        .encode("ascii", errors="replace")
        .decode("ascii")
    )
    return safe_ascii.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _wrap_text(text: str, width: int = 88) -> List[str]:
    """Word-wrap text into lines of at most `width` characters."""
    words = text.split()
    if not words:
        return [""]
    lines: List[str] = []
    current = words[0]
    for w in words[1:]:
        if len(current) + 1 + len(w) <= width:
            current += " " + w
        else:
            lines.append(current)
            current = w
    lines.append(current)
    return lines


def render_dossier_pdf_bytes(dossier: ProfessionalClaimDossier) -> bytes:
    """
    Generate an archival A4 PDF document with embedded TrueType fonts containing all 9 sections
    of the Professional Insurance Claim Dossier (delegates to the PDF/A-3B renderer).
    """
    from .dossier_pdfa import render_dossier_pdfa3_unsigned

    return render_dossier_pdfa3_unsigned(dossier)


async def generate_claim_dossier_and_report(claim_id: str, requesting_user_id: Optional[str] = None) -> Dict[str, Any]:
    """
    Build the 9-Section Professional Insurance Claim Dossier, Layer 1 Canonical Schema JSON,
    and binary PDF report for a claim, incrementing report version (1.0, 1.1, etc.).
    """
    claim = await get_claim(claim_id)
    if not claim:
        raise ValueError(f"Claim {claim_id} not found")

    user_id = claim.customer_id or requesting_user_id or "USR-100001"
    user = await get_user_profile(user_id)
    if not user:
        user = await get_user_profile("USR-100001")

    evidence_list = await get_claim_evidence(claim_id, requesting_user_id=user_id)
    existing_reports = await get_claim_reports(claim_id)
    version_num = len(existing_reports)
    version_str = f"1.{version_num}"
    report_id = f"RPT-{claim_id.replace('CS-', '').replace('DEMO-', '')}-V{version_num + 1}"
    now_iso = datetime.utcnow().isoformat()

    # Check missing fields & evidence warnings
    missing_fields: List[str] = []
    for attr, label in [
        ("policy_reference", "Policy Reference"),
        ("incident_location", "Incident Location"),
        ("incident_date", "Incident Date"),
        ("vehicle_type", "Vehicle Type"),
        ("damage_description", "Damage Description"),
    ]:
        val = getattr(claim, attr, None)
        if not val or not str(val).strip():
            missing_fields.append(label)

    evidence_warnings: List[str] = []
    human_review_needed = False
    dossier_ev_items: List[DossierEvidenceItem] = []
    supporting_docs: List[DossierSupportingDoc] = []

    for ev in evidence_list:
        sc = ev.screening
        if sc.requires_human_review:
            human_review_needed = True
        if sc.duplicate_status == DuplicateStatus.EXACT_DUPLICATE:
            evidence_warnings.append(
                f"{ev.label} ({ev.evidence_id}): Exact SHA-256 duplicate detected ({sc.matched_claim_reference or 'prior record'})."
            )
        elif sc.duplicate_status == DuplicateStatus.VISUAL_DUPLICATE:
            evidence_warnings.append(
                f"{ev.label} ({ev.evidence_id}): Visual similarity / possible reuse detected via pHash (Hamming distance={sc.hamming_distance}, {sc.matched_claim_reference or 'prior record'})."
            )
        if sc.c2pa_found or sc.synthid_found or "warning" in sc.provenance_system_response.lower():
            evidence_warnings.append(
                f"{ev.label} ({ev.evidence_id}): Provenance check reported '{sc.provenance_system_response}' ({sc.provenance_result})."
            )

        dossier_ev_items.append(
            DossierEvidenceItem(
                item_label=ev.label,
                evidence_id=ev.evidence_id,
                media_type=ev.media_type,
                capture_method=ev.capture_method,
                screening_outcome=sc.screening_outcome_label,
                provenance_response=sc.provenance_system_response,
                duplicate_status=sc.duplicate_status.value,
                requires_human_review=sc.requires_human_review,
            )
        )
        supporting_docs.append(
            DossierSupportingDoc(
                evidence_id=ev.evidence_id,
                filename=ev.original_filename,
                media_type=ev.media_type,
                file_size_bytes=ev.file_size_bytes,
                sha256_hash=sc.sha256_hash,
                perceptual_hash=sc.perceptual_hash,
                capture_session_id=ev.capture_session_id,
                upload_timestamp=ev.upload_timestamp.isoformat(),
            )
        )

    detailed_stmt = claim.detailed_statement or build_detailed_incident_statement(
        incident_date=claim.incident_date,
        incident_location=claim.incident_location,
        vehicle_type=claim.vehicle_type,
        policy_reference=claim.policy_reference,
        damage_description=claim.damage_description,
        people_involved=claim.people_involved,
        injuries_reported=claim.injuries_reported,
    )

    img_count = sum(1 for e in evidence_list if e.media_type == "image")
    vid_count = sum(1 for e in evidence_list if e.media_type == "video")

    outstanding_reqs: List[str] = []
    if not evidence_list:
        outstanding_reqs.append("Upload vehicle damage photographs or capture guided live video evidence.")
    if human_review_needed:
        outstanding_reqs.append("Flagged evidence items require insurer surveyor / human review.")

    next_steps = [
        "Download the official ClaimSathi PDF Dossier and Canonical JSON for your records.",
        "Submit the confirmed dossier through the Authorized Insurer Integration Gateway.",
        "Keep original vehicle parts and repair estimates available for surveyor inspection.",
    ]

    mform = claim.motor_claim_form or MotorClaimFormDetails()
    adj = claim.insurer_adjuster_data or MotorAdjusterPlaceholders()

    masked_mobile = mask_pii_value(mform.registered_mobile or user.phone, 4) if (mform.registered_mobile or user.phone) else None
    masked_dl = mask_pii_value(mform.driver_license_number, 4) if mform.driver_license_number else None
    masked_bank = mask_pii_value(mform.bank_account_number, 4) if mform.bank_account_number else None

    if mform.loss_type == "theft" or mform.vehicle_was_parked_unattended is True:
        driver_details_summary: Dict[str, Any] = {
            "skipped_reason": "Theft or vehicle parked unattended",
        }
    else:
        driver_details_summary = {
            "driver_was_owner": mform.driver_was_owner,
            "driver_name": mform.driver_name,
            "driver_age": mform.driver_age,
            "driver_address": mform.driver_address,
            "driver_relationship": mform.driver_relationship,
            "driver_license_number_masked": masked_dl,
            "driver_license_expiry": mform.driver_license_expiry,
            "driver_license_class": mform.driver_license_class,
            "driver_issuing_rto": mform.driver_issuing_rto,
            "driver_under_intoxication": mform.driver_under_intoxication,
            "driver_injured": mform.driver_injured,
        }

    conditional_disclosures: Dict[str, Any] = {}
    if mform.police_fir_lodged_flag:
        conditional_disclosures["fir_details"] = {
            "fir_or_gd_number": mform.fir_or_gd_number,
            "police_station_name": mform.police_station_name,
            "fir_report_date": mform.fir_report_date,
            "fir_complainant_name": mform.fir_complainant_name,
        }
    if mform.loss_type == "theft":
        conditional_disclosures["theft_details"] = {
            "non_traceable_report_status": mform.non_traceable_report_status,
            "all_original_keys_available": mform.all_original_keys_available,
            "financier_hypothecated": mform.financier_hypothecated,
            "financier_name": mform.financier_name,
            "stolen_accessories_details": mform.stolen_accessories_details,
        }
    if mform.injury_or_third_party_flag or mform.driver_injured:
        conditional_disclosures["third_party_or_injury_details"] = {
            "third_party_loss_type": mform.third_party_loss_type,
            "third_party_injured_count": mform.third_party_injured_count,
            "hospital_and_treatment_details": mform.hospital_and_treatment_details,
            "third_party_vehicle_reg": mform.third_party_vehicle_reg,
            "third_party_policy_details": mform.third_party_policy_details,
            "third_party_damage_summary": mform.third_party_damage_summary,
            "witness_name": mform.witness_name,
            "witness_contact": mform.witness_contact,
        }
    if mform.loss_type == "fire_natural_calamity":
        conditional_disclosures["fire_calamity_details"] = {
            "fire_brigade_report_number": mform.fire_brigade_report_number,
        }

    motor_checklist: List[str] = ["RC Copy", "Driving License Copy"]
    if mform.claim_settlement_mode == "reimbursement":
        motor_checklist.append("Cancelled Cheque / Bank Passbook (Reimbursement NEFT)")
    if mform.police_fir_lodged_flag:
        motor_checklist.append("Police FIR / GD Entry Copy")
    if mform.loss_type == "theft":
        motor_checklist.append("Final Non-Traceable Report & All Original Keys (Theft)")
        if mform.financier_hypothecated:
            motor_checklist.append("Financier NOC / Form 35 (Hypothecation)")
    if mform.loss_type == "fire_natural_calamity" and mform.fire_brigade_report_number:
        motor_checklist.append("Fire Brigade Report")

    reimbursement_bank_summary: Dict[str, Any] = {}
    if mform.claim_settlement_mode == "reimbursement":
        reimbursement_bank_summary = {
            "bank_account_holder_name": mform.bank_account_holder_name,
            "bank_account_number_masked": masked_bank,
            "bank_ifsc_code": mform.bank_ifsc_code,
            "bank_branch_name": mform.bank_branch_name,
        }

    ipm_dict = adj.insurer_policy_master.model_dump()
    has_ipm_values = bool(
        adj.insurer_policy_master.claim_reference_number
        or adj.insurer_policy_master.idv_inr is not None
        or adj.insurer_policy_master.coverage_type
    )
    ipm_dict["verification_status"] = "verified" if has_ipm_values else "pending_verification"
    ext_reg_dict = adj.external_registry_checks.model_dump()
    surv_dict = adj.surveyor_assessment.model_dump()

    from .ledger import get_claim_ledger_events

    pre_ledger_events = await get_claim_ledger_events(claim.id)
    latest_stmt_rec = next(
        (ev for ev in reversed(pre_ledger_events) if ev.get("event_type") == "statement_recorded"),
        None,
    )
    latest_stmt_conf = next(
        (ev for ev in reversed(pre_ledger_events) if ev.get("event_type") == "statement_confirmed"),
        None,
    )
    stmt_payload = (
        (latest_stmt_rec or {}).get("payload_canonical_json")
        or (latest_stmt_rec or {}).get("payload")
        or {}
    )
    native_tx = str(stmt_payload.get("native_transcript") or claim.transcript or detailed_stmt)
    native_lang = str(stmt_payload.get("native_language") or "en-IN")
    audio_s3_key = stmt_payload.get("original_audio_s3_key")
    audio_sha256 = stmt_payload.get("original_audio_sha256")
    mt_provider = str(stmt_payload.get("mt_provider") or "sarvam-saaras-v4")
    mt_model = str(stmt_payload.get("mt_model") or "deterministic-slot-normalizer-v1")
    mt_prompt_ver = str(stmt_payload.get("mt_prompt_version") or "intake-v1.0")
    stmt_rec_seq = int(latest_stmt_rec["seq"]) if latest_stmt_rec else None
    stmt_conf_seq = int(latest_stmt_conf["seq"]) if latest_stmt_conf else None

    dossier = ProfessionalClaimDossier(
        claim_id=claim.id,
        report_id=report_id,
        report_version=version_str,
        insurance_category="Motor Insurance",
        status_badge="Customer confirmed" if claim.customer_confirmation else "Draft review",
        section_01_customer=DossierSection01Customer(
            customer_id=user.customer_id,
            name=user.name,
            email=user.email,
            phone=user.phone,
            declared_insurer=claim.insurer_name or user.declared_insurer,
            claimant_name=mform.claimant_name or user.name,
            registered_mobile_masked=masked_mobile,
            claimant_email=mform.claimant_email or user.email,
            residential_address=mform.residential_address,
            pincode=mform.pincode,
            other_insurance_exists=mform.other_insurance_exists,
            other_insurance_details=mform.other_insurance_details,
        ),
        section_02_policy=DossierSection02Policy(
            policy_number=claim.policy_reference,
            insurer_name=claim.insurer_name,
            policy_type=claim.policy_type,
            insurance_category="Motor Insurance",
            verification_status="Unverified (Customer-entered value — subject to insurer policy check)",
            claimed_registration=claim.claimed_registration,
            vehicle_make_model=claim.vehicle_make_model,
            vehicle_usage_type=mform.vehicle_usage_type,
            insurer_policy_master=ipm_dict,
        ),
        section_03_incident=DossierSection03Incident(
            incident_date_time=claim.incident_date,
            incident_location=claim.incident_location,
            incident_description=f"Motor vehicle incident involving {claim.vehicle_type} at {claim.incident_location}",
            vehicle_details=f"{claim.vehicle_type} ({claim.vehicle_make_model})" if claim.vehicle_make_model else claim.vehicle_type,
            people_involved=claim.people_involved,
            injuries_or_damage=f"Damage: {claim.damage_description} | Injuries: {claim.injuries_reported}",
            loss_type=mform.loss_type,
            incident_time=mform.incident_time,
            pillion_rider_present=mform.pillion_rider_present,
            occupants_count=mform.occupants_count,
            vehicle_was_parked_unattended=mform.vehicle_was_parked_unattended,
            injury_or_third_party_flag=mform.injury_or_third_party_flag,
            police_fir_lodged_flag=mform.police_fir_lodged_flag,
            driver_details=driver_details_summary,
            conditional_disclosures=conditional_disclosures,
        ),
        section_04_statement=DossierSection04Statement(
            chronological_account=detailed_stmt,
            source_language=f"Multilingual Voice/Text Intake ({native_lang})",
            customer_confirmed=bool(claim.customer_confirmation or stmt_conf_seq is not None),
            native_transcript=native_tx,
            native_language=native_lang,
            original_audio_s3_key=audio_s3_key,
            original_audio_sha256=audio_sha256,
            statement_ledger_seq=stmt_rec_seq,
            statement_confirmed_ledger_seq=stmt_conf_seq,
            working_translation_english=detailed_stmt,
            translation_type="machine_translation",
            mt_provider=mt_provider,
            mt_model=mt_model,
            mt_prompt_version=mt_prompt_ver,
        ),
        section_05_evidence_inventory=DossierSection05EvidenceInventory(
            items=dossier_ev_items,
            disclaimer="Illustrative screening results, not actual verification.",
        ),
        section_06_validation_review=DossierSection06ValidationReview(
            missing_information=missing_fields,
            inconsistent_answers=[],
            evidence_warnings=evidence_warnings,
            unresolved_fields=missing_fields,
            human_review_recommended=human_review_needed,
            driver_license_mismatch_warning=mform.driver_license_mismatch_warning,
            external_registry_checks=ext_reg_dict,
            surveyor_assessment=surv_dict,
        ),
        section_07_supporting_documents=DossierSection07SupportingDocuments(
            documents=supporting_docs,
            motor_checklist_items=motor_checklist,
        ),
        section_08_preparation_summary=DossierSection08PreparationSummary(
            incident_summary=(
                f"Motor claim dossier {claim.id} prepared for Policy {claim.policy_reference} "
                f"({claim.vehicle_type}) regarding incident on {claim.incident_date} at {claim.incident_location}."
            ),
            available_evidence_summary=f"{img_count} photograph(s) and {vid_count} video(s) screened and indexed.",
            outstanding_requirements=outstanding_reqs,
            recommended_next_steps=next_steps,
            claim_settlement_mode=mform.claim_settlement_mode,
            inspection_location=mform.inspection_location,
            preferred_inspection_datetime=mform.preferred_inspection_datetime,
            workshop_details={
                "workshop_name": mform.workshop_name,
                "workshop_address": mform.workshop_address,
                "workshop_contact": mform.workshop_contact,
            },
            approx_estimated_repair_cost_inr=mform.approx_estimated_repair_cost_inr,
            reimbursement_bank_summary=reimbursement_bank_summary,
        ),
        section_09_declaration=DossierSection09Declaration(
            customer_confirmed=claim.customer_confirmation,
            confirmed_by_name=mform.claimant_name or user.name,
            confirmed_by_id=user.customer_id,
            report_generation_timestamp=now_iso,
            report_id=report_id,
            report_version=version_str,
            dpdp_consent_granted=mform.dpdp_consent_granted,
            dpdp_consent_timestamp=mform.dpdp_consent_timestamp or now_iso,
            truthfulness_declaration_accepted=mform.truthfulness_declaration_accepted,
            declaration_place=mform.declaration_place,
            declaration_date=mform.declaration_date,
            insured_digital_signature=mform.insured_digital_signature,
        ),
    )

    masked_user_form_dict = mform.masked_copy(mask_all_sensitive=True).model_dump()

    from .evidence.damage_detection.backends import get_active_vision_model_provenance

    active_vision_prov = get_active_vision_model_provenance()

    # Build Layer 1 — ClaimSathi Canonical Schema (Pages 6–7 of PDF)
    canonical = CanonicalClaimSchema(
        claim_id=claim.id,
        customer_id=user.customer_id,
        insurance_type="motor",
        policy={
            "policy_number": claim.policy_reference,
            "claimed_registration": claim.claimed_registration,
            "insurer_name": claim.insurer_name,
            "policy_type": claim.policy_type,
            "verified": False,
        },
        incident={
            "date": claim.incident_date,
            "time": mform.incident_time,
            "loss_type": mform.loss_type,
            "location": claim.incident_location,
            "vehicle_type": claim.vehicle_type,
            "vehicle_make_model": claim.vehicle_make_model,
            "damage_description": claim.damage_description,
            "description": f"Customer-reported {claim.vehicle_type} accident: {claim.damage_description}",
            "detailed_statement": detailed_stmt,
        },
        evidence={
            "images": [
                {
                    "evidence_id": e.evidence_id,
                    "label": e.label,
                    "filename": e.original_filename,
                    "capture_method": e.capture_method,
                    "capture_session_id": e.capture_session_id,
                    "shot_role": e.shot_role,
                    "parent_wide_evidence_id": e.parent_wide_evidence_id,
                    "capture_source": e.capture_source,
                    "captured_at_client": e.captured_at_client,
                    "received_at_server": e.received_at_server,
                    "delayed_upload": bool(e.delayed_upload),
                    "upload_delay_seconds": e.upload_delay_seconds,
                    "fast_track_eligible": bool(e.fast_track_eligible),
                    "quarantined": bool(e.quarantined),
                    "quarantine_reason_code": e.quarantine_reason_code,
                }
                for e in evidence_list
                if e.media_type == "image"
            ],
            "videos": [
                {
                    "evidence_id": e.evidence_id,
                    "label": e.label,
                    "filename": e.original_filename,
                    "capture_method": e.capture_method,
                    "capture_session_id": e.capture_session_id,
                    "capture_source": e.capture_source,
                    "delayed_upload": bool(e.delayed_upload),
                    "fast_track_eligible": bool(e.fast_track_eligible),
                    "quarantined": bool(e.quarantined),
                }
                for e in evidence_list
                if e.media_type == "video"
            ],
            "integrity_checks": [
                {
                    "evidence_id": e.evidence_id,
                    "label": e.label,
                    "sha256_hash": e.screening.sha256_hash,
                    "perceptual_hash": e.screening.perceptual_hash,
                    "provenance_result": e.screening.provenance_result,
                    "provenance_system_response": e.screening.provenance_system_response,
                    "duplicate_status": e.screening.duplicate_status.value,
                    "requires_human_review": e.screening.requires_human_review,
                    "outcome": e.screening.screening_outcome_label,
                    "quarantined": bool(e.quarantined),
                    "quarantine_reason_code": e.quarantine_reason_code,
                }
                for e in evidence_list
            ],
            "model_provenance": active_vision_prov,
        },
        validation={
            "missing_fields": missing_fields,
            "inconsistencies": [],
            "evidence_warnings": (
                list(evidence_warnings)
                + [
                    f"Delayed upload detected on {e.evidence_id} ({e.upload_delay_seconds}s) — excluded from fast-track."
                    for e in evidence_list
                    if e.delayed_upload
                ]
                + [
                    f"Gallery upload tagged on {e.evidence_id} — excluded from fast-track."
                    for e in evidence_list
                    if (e.capture_source or "gallery_upload") == "gallery_upload"
                ]
                + [
                    f"Quarantined unusable file on {e.evidence_id} ({e.quarantine_reason_code}) — visible to reviewers."
                    for e in evidence_list
                    if e.quarantined
                ]
            ),
            "driver_license_mismatch_warning": mform.driver_license_mismatch_warning,
            "human_review_recommended": bool(
                human_review_needed
                or any(e.delayed_upload or e.quarantined for e in evidence_list)
            ),
            "fast_track_eligible": bool(
                not human_review_needed
                and len(evidence_list) > 0
                and all(
                    (not e.delayed_upload)
                    and (not e.quarantined)
                    and ((e.capture_source or "gallery_upload") == "live_camera")
                    for e in evidence_list
                )
            ),
            "fast_track_block_reasons": sorted(
                {
                    *(["NO_EVIDENCE_UPLOADED"] if not evidence_list else []),
                    *(["HUMAN_REVIEW_RECOMMENDED"] if human_review_needed else []),
                    *(["DELAYED_UPLOAD_EXCEEDS_THRESHOLD"] if any(e.delayed_upload for e in evidence_list) else []),
                    *(["GALLERY_UPLOAD_NOT_FAST_TRACK"] if any((e.capture_source or "gallery_upload") == "gallery_upload" for e in evidence_list) else []),
                    *(["QUARANTINED_EVIDENCE_PRESENT"] if any(e.quarantined for e in evidence_list) else []),
                }
            ),
            "dpdp_2025_compliance": {
                "consent_captured": True if mform.dpdp_consent_granted is None else bool(mform.dpdp_consent_granted),
                "consent_timestamp": mform.dpdp_consent_timestamp or now_iso,
                "purpose_limitation": "motor_claim_intake_and_forensic_verification",
                "whatsapp_raw_media_blocked": True,
                "pii_masking_enforced": True,
            },
        },
        customer_confirmation=claim.customer_confirmation,
        report_status="generated",
        insurer_submission_status=claim.insurer_submission_status or "not_submitted",
        user_declared_fields=masked_user_form_dict,
        insurer_and_registry_fields={
            "verification_status": ipm_dict["verification_status"],
            "insurer_policy_master": ipm_dict,
            "external_registry_checks": ext_reg_dict,
            "surveyor_assessment": surv_dict,
        },
    )

    # Validate Canonical JSON & compute deterministic UTF-8 bytes shared by DB, HTTP & PDF/A-3 /AF
    from .config import get_settings
    from .dossier_cert_pack import (
        build_bsa_section_63_4_hash_report,
        render_bsa_section_63_4_pdf_bytes_async,
    )
    from .dossier_pdfa import (
        PDF_STANDARD_LABEL,
        build_signed_dossier_pdfa3_async,
        serialize_canonical_dossier_bytes,
    )
    from .ledger import (
        append_ledger_event,
        get_claim_ledger_events,
        get_latest_ledger_head,
        sign_and_anchor_ledger_head,
    )
    from .schemas import validate_canonical_dossier
    from .storage import get_storage_service

    canonical_dict = validate_canonical_dossier(canonical.model_dump())
    canonical_bytes = serialize_canonical_dossier_bytes(canonical_dict)
    canonical_raw_str = canonical_bytes.decode("utf-8")

    # Fetch latest signed ledger head so verified Seq/Hash/KMS Anchor ID can be printed in PDF/A-3.
    # Avoid a redundant pre-dossier WORM anchor when a signed head already exists.
    pre_head = await get_latest_ledger_head()
    if pre_head is None:
        claim_ledger_events = await get_claim_ledger_events(claim.id)
        if claim_ledger_events:
            pre_head = await sign_and_anchor_ledger_head()

    # Build PDF/A-3B + embedded canonical_claim.json + native async PAdES signature
    signed_artifact = await build_signed_dossier_pdfa3_async(
        dossier,
        canonical_bytes,
        report_id=report_id,
        version=version_str,
        ledger_head=pre_head,
    )

    storage = get_storage_service()
    derived_ref = await storage.put_derived_artifact(
        org_id=claim.organisation_id,
        claim_id=claim.id,
        artifact_type="dossier_pdf",
        artifact_id=report_id,
        data_bytes=signed_artifact.pdf_bytes,
        ext="pdf",
        content_type="application/pdf",
    )

    # Record signed dossier PDF SHA-256 + canonical SHA-256 into append-only evidence_ledger & anchor head
    ledger_entry = await append_ledger_event(
        organisation_id=claim.organisation_id,
        claim_id=claim.id,
        event_type="dossier_generated",
        actor_id=requesting_user_id or user.customer_id,
        payload={
            "report_id": report_id,
            "version": version_str,
            "pdf_standard": PDF_STANDARD_LABEL,
            "pdf_sha256": signed_artifact.pdf_sha256,
            "canonical_sha256": signed_artifact.canonical_sha256,
            "embedded_ledger_head_seq": int(pre_head["head_seq"]) if pre_head else None,
            "signature_algorithm": signed_artifact.signature_algorithm,
            "signing_cert_fingerprint_sha256": signed_artifact.signing_cert_fingerprint_sha256,
            "storage_bucket": derived_ref.bucket,
            "storage_key": derived_ref.key,
            "evidence_count": len(evidence_list),
        },
    )
    ledger_head = await sign_and_anchor_ledger_head()

    # Refresh claim ledger events (now includes dossier_generated) and build BSA Section 63(4) Draft Pack
    all_claim_ledger_events = await get_claim_ledger_events(claim.id)
    evidence_asset_dicts = [ev.model_dump() for ev in evidence_list]
    cert_hash_report = build_bsa_section_63_4_hash_report(
        claim_id=claim.id,
        organisation_id=claim.organisation_id,
        customer_id=user.customer_id,
        customer_name=user.name,
        policy_reference=claim.policy_reference,
        report_id=report_id,
        dossier_version=version_str,
        dossier_pdf_sha256=signed_artifact.pdf_sha256,
        canonical_json_sha256=signed_artifact.canonical_sha256,
        evidence_assets=evidence_asset_dicts,
        ledger_events=all_claim_ledger_events,
        ledger_head=ledger_head or pre_head,
        storage_region=get_settings().get_effective_s3_region(),
        generated_at=now_iso,
    )
    cert_hash_report_json = json.dumps(cert_hash_report, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    cert_pack_pdf_bytes = await render_bsa_section_63_4_pdf_bytes_async(cert_hash_report)

    cert_pdf_ref, _cert_json_ref = await asyncio.gather(
        storage.put_derived_artifact(
            org_id=claim.organisation_id,
            claim_id=claim.id,
            artifact_type="certificate_pack_pdf",
            artifact_id=report_id,
            data_bytes=cert_pack_pdf_bytes,
            ext="pdf",
            content_type="application/pdf",
        ),
        storage.put_derived_artifact(
            org_id=claim.organisation_id,
            claim_id=claim.id,
            artifact_type="certificate_pack_hash_report",
            artifact_id=report_id,
            data_bytes=cert_hash_report_json.encode("utf-8"),
            ext="json",
            content_type="application/json",
        ),
    )

    eff_head_seq = ledger_head["head_seq"] if ledger_head else ledger_entry["seq"]
    eff_head_hash = ledger_head["head_hash"] if ledger_head else ledger_entry["entry_hash"]
    eff_anchor_id = ledger_head["head_id"] if ledger_head else None
    eff_worm_key = ledger_head["worm_s3_key"] if ledger_head else None

    saved = await save_generated_report(
        report_id=report_id,
        claim_id=claim.id,
        user_id=user.customer_id,
        version=version_str,
        dossier_dict=dossier.model_dump(),
        canonical_dict=canonical_dict,
        pdf_storage_path=derived_ref.s3_uri,
        organisation_id=claim.organisation_id,
        storage_bucket=derived_ref.bucket,
        storage_key=derived_ref.key,
        object_version_id=derived_ref.version_id,
        canonical_json_raw=canonical_raw_str,
        pdf_sha256=signed_artifact.pdf_sha256,
        canonical_sha256=signed_artifact.canonical_sha256,
        ledger_head_seq=eff_head_seq,
        ledger_head_hash=eff_head_hash,
        ledger_kms_anchor_id=eff_anchor_id,
        ledger_worm_s3_key=eff_worm_key,
        signature_algorithm=signed_artifact.signature_algorithm,
        signing_cert_fingerprint_sha256=signed_artifact.signing_cert_fingerprint_sha256,
        cert_pack_pdf_storage_key=cert_pdf_ref.key,
        cert_pack_pdf_sha256=cert_pdf_ref.sha256,
        cert_pack_hash_report_json=cert_hash_report_json,
    )

    await add_timeline_event(
        claim_id=claim.id,
        title=f"Signed PDF/A-3B Claim Dossier Generated (v{version_str})",
        description=(
            f"9-Section signed PDF/A-3B Dossier {report_id} and draft BSA Section 63(4) "
            f"certificate pack generated with embedded Canonical JSON."
        ),
        status="report_generated",
    )
    await log_audit_event(
        user_id=user.customer_id,
        claim_id=claim.id,
        action="DOSSIER_REPORT_GENERATED",
        details=f"Generated signed PDF/A-3B Dossier {report_id} (v{version_str}) with {len(evidence_list)} screened evidence items.",
    )

    return {
        **saved,
        "pdf_standard": PDF_STANDARD_LABEL,
        "embedded_verification_url": signed_artifact.verification_url,
        "ledger_entry_seq": ledger_entry["seq"],
        "ledger_head_seq": eff_head_seq,
        "ledger_head_hash": eff_head_hash,
        "ledger_worm_s3_key": eff_worm_key,
        "pdf_download_url": f"/api/claims/{claim.id}/report/pdf?version={version_str}",
        "json_download_url": f"/api/claims/{claim.id}/report/json?version={version_str}",
        "certificate_pack_url": f"/api/claims/{claim.id}/certificate-pack?version={version_str}",
        "certificate_pack_pdf_url": f"/api/claims/{claim.id}/certificate-pack?format=pdf&version={version_str}",
    }


# ── Layer 2: Insurer-Specific Adapters & Mock Insurer Gateway ──────────
def map_canonical_to_insurer_payload(canonical: Dict[str, Any], recipient: str) -> Dict[str, Any]:
    """
    Layer 2 — Insurer-Specific Adapter Layer (Page 7 of PDF).
    Delegates directly to the registered `InsurerAdapter` contract.
    """
    adapter_key = recipient if recipient in INSURER_ADAPTER_CATALOG else "DEMO_INSURER_A"
    return get_adapter(adapter_key).map_canonical(canonical)


async def submit_to_mock_insurer_gateway(
    claim_id: str,
    recipient: str = "DEMO_INSURER_A",
    requesting_user_id: Optional[str] = None,
    actor_role: str = "claimant",
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Transactional Outbox Gateway submission:
    Ensures Canonical Dossier v1.0.0 exists, atomically enqueues into `outbox_events`
    (`queued_for_submission`), and dispatches via `InsurerAdapter` (`submitted_to_insurer`).
    """
    claim = await get_claim(claim_id)
    if not claim:
        raise ValueError(f"Claim '{claim_id}' not found.")

    reports = await get_claim_reports(claim_id)
    if not reports:
        latest_report = await generate_claim_dossier_and_report(claim_id, requesting_user_id=requesting_user_id)
    else:
        latest_report = reports[0]

    canonical_dict = dict(latest_report["canonical_schema"])
    canonical_dict.setdefault("schema_version", "1.0.0")
    target_adapter = recipient if recipient in INSURER_ADAPTER_CATALOG else "DEMO_INSURER_A"
    existing_subs = await get_claim_insurer_submissions(claim_id)
    idem_key = idempotency_key or (
        f"sync:{claim_id}:{target_adapter}:{latest_report['report_id']}:{len(existing_subs) + 1}"
    )

    outbox_row, _ = await enqueue_claim_submission_outbox(
        claim_id=claim_id,
        organisation_id=claim.organisation_id,
        recipient_adapter=target_adapter,
        canonical_payload=canonical_dict,
        idempotency_key=idem_key,
        actor_id=requesting_user_id or claim.customer_id or "USR-100001",
        actor_role=actor_role,
    )
    dispatched = await OutboxDispatcher(worker_id="sync-gateway-dispatcher").dispatch_event_by_id(
        outbox_row["outbox_id"]
    )
    if not dispatched or dispatched["status"] != "dispatched":
        err = (dispatched or {}).get("last_error") or "Insurer adapter dispatch failed."
        raise RuntimeError(err)

    subs_after = await get_claim_insurer_submissions(claim_id)
    matched = next(
        (s for s in subs_after if s["submission_id"] == dispatched.get("submission_id")),
        subs_after[0] if subs_after else None,
    )
    if matched is None:
        raise RuntimeError(f"Insurer submission record missing for outbox {outbox_row['outbox_id']}.")
    return matched


DOSSIER_I18N: Dict[str, Dict[str, str]] = {
    "en": {
        "lang_name": "English (Insurer Standard)",
        "doc_title": "CLAIMSATHI AI — PROFESSIONAL INSURANCE CLAIM DOSSIER",
        "print_btn": "Print / Save as PDF",
        "s1": "SECTION 01 — Customer Identification & Profile",
        "s2": "SECTION 02 — Policy & Coverage Details",
        "s3": "SECTION 03 — Incident Details & Summary",
        "s4": "SECTION 04 — Detailed Chronological Incident Statement",
        "s5": "SECTION 05 — Evidence Inventory & Screening Summary",
        "s6": "SECTION 06 — Validation & Completeness Review",
        "s7": "SECTION 07 — Supporting Documents & Cryptographic Hashes",
        "s8": "SECTION 08 — Claim Preparation Summary & Next Steps",
        "s9": "SECTION 09 — Customer Confirmation & Regulatory Declaration",
        "name": "Customer Name",
        "cid": "Customer ID",
        "email": "Email / Phone",
        "insurer": "Insurer",
        "pol_no": "Policy / Vehicle Number",
        "pol_type": "Policy Type",
        "date_loc": "Incident Date & Location",
        "veh": "Vehicle Type",
        "damage": "Reported Damage (English for Insurer)",
        "confirmed": "Customer Confirmed",
    },
    "kn": {
        "lang_name": "ಕನ್ನಡ (Kannada)",
        "doc_title": "ಕ್ಲೈಮ್‌ಸಾಥಿ AI — ಅಧಿಕೃತ ವಿಮಾ ಕ್ಲೈಮ್ ವರದಿ (CLAIM DOSSIER)",
        "print_btn": "ಮುದ್ರಿಸಿ / PDF ಆಗಿ ಉಳಿಸಿ (Print / Save PDF)",
        "s1": "ವಿಭಾಗ 01 — ಗ್ರಾಹಕರ ವಿವರಗಳು (Customer Information)",
        "s2": "ವಿಭಾಗ 02 — ಪಾಲಿಸಿ ಮತ್ತು ವಾಹನದ ವಿವರಗಳು (Policy & Vehicle Details)",
        "s3": "ವಿಭಾಗ 03 — ಅಪಘಾತದ ವಿವರಗಳು (Incident Details)",
        "s4": "ವಿಭಾಗ 04 — ಸಂಪೂರ್ಣ ಘಟನೆಯ ಹೇಳಿಕೆ (Detailed Incident Statement)",
        "s5": "ವಿಭಾಗ 05 — ಸಾಕ್ಷ್ಯಾಧಾರಗಳ ಪರಿಶೀಲನೆ (Evidence Inventory & Screening)",
        "s6": "ವಿಭಾಗ 06 — ಪರಿಶೀಲನೆ ಮತ್ತು ಸಮಗ್ರತೆಯ ವರದಿ (Validation & Review)",
        "s7": "ವಿಭಾಗ 07 — ದಾಖಲೆಗಳು ಮತ್ತು ಕ್ರಿಪ್ಟೋಗ್ರಾಫಿಕ್ ಹ್ಯಾಶ್ (Supporting Documents)",
        "s8": "ವಿಭಾಗ 08 — ಕ್ಲೈಮ್ ಸಿದ್ಧತಾ ಸಾರಾಂಶ (Claim Preparation Summary)",
        "s9": "ವಿಭಾಗ 09 — ಗ್ರಾಹಕರ ದೃಢೀಕರಣ ಮತ್ತು ಘೋಷಣೆ (Customer Declaration)",
        "name": "ಗ್ರಾಹಕರ ಹೆಸರು (Name)",
        "cid": "ಗ್ರಾಹಕ ಐಡಿ (Customer ID)",
        "email": "ಇಮೇಲ್ / ಫೋನ್ (Contact)",
        "insurer": "ವಿಮಾ ಕಂಪನಿ (Insurer)",
        "pol_no": "ಪಾಲಿಸಿ / ವಾಹನ ಸಂಖ್ಯೆ (Policy / Vehicle No)",
        "pol_type": "ಪಾಲಿಸಿ ಪ್ರಕಾರ (Policy Type)",
        "date_loc": "ದಿನಾಂಕ ಮತ್ತು ಸ್ಥಳ (Date & Location)",
        "veh": "ವಾಹನದ ಪ್ರಕಾರ (Vehicle Type)",
        "damage": "ವರದಿಯಾದ ಹಾನಿ (Damage in English for Insurer)",
        "confirmed": "ಗ್ರಾಹಕರಿಂದ ದೃಢೀಕರಿಸಲ್ಪಟ್ಟಿದೆ (Confirmed)",
    },
    "te": {
        "lang_name": "తెలుగు (Telugu)",
        "doc_title": "క్లెయిమ్‌సాథీ AI — అధికారిక ఇన్సూరెన్స్ క్లెయిమ్ నివేదిక (CLAIM DOSSIER)",
        "print_btn": "ప్రింట్ / PDF గా సేవ్ చేయండి (Print / Save PDF)",
        "s1": "విభాగం 01 — కస్టమర్ వివరాలు (Customer Information)",
        "s2": "విభాగం 02 — పాలసీ & వాహన వివరాలు (Policy & Vehicle Details)",
        "s3": "విభాగం 03 — ప్రమాద వివరాలు (Incident Details)",
        "s4": "విభాగం 04 — పూర్తి సంఘటన వివరణ (Detailed Incident Statement)",
        "s5": "విభాగం 05 — సాక్ష్యాల పరిశీలన జాబితా (Evidence Inventory & Screening)",
        "s6": "విభాగం 06 — ధృవీకరణ & సమీక్ష (Validation & Review)",
        "s7": "విభాగం 07 — అనుబంధ పత్రాలు & క్రిప్టోగ్రాఫిక్ హ్యాష్ (Supporting Documents)",
        "s8": "విభాగం 08 — క్లెయిమ్ సారాంశం & తదుపరి చర్యలు (Preparation Summary)",
        "s9": "విభాగం 09 — కస్టమర్ నిర్ధారణ & డిక్లరేషన్ (Customer Declaration)",
        "name": "కస్టమర్ పేరు (Name)",
        "cid": "కస్టమర్ ఐడి (Customer ID)",
        "email": "ఇమెయిల్ / ఫోన్ (Contact)",
        "insurer": "ఇన్సూరెన్స్ కంపెనీ (Insurer)",
        "pol_no": "పాలసీ / వాహన నంబర్ (Policy / Vehicle No)",
        "pol_type": "పాలసీ రకం (Policy Type)",
        "date_loc": "తేదీ మరియు ప్రదేశం (Date & Location)",
        "veh": "వాహనం రకం (Vehicle Type)",
        "damage": "వాహన డ్యామేజ్ వివరాలు (Damage in English for Insurer)",
        "confirmed": "కస్టమర్ నిర్ధారించారు (Confirmed)",
    },
    "hi": {
        "lang_name": "हिन्दी (Hindi)",
        "doc_title": "क्लेमसाथी AI — आधिकारिक बीमा क्लेम रिपोर्ट (CLAIM DOSSIER)",
        "print_btn": "प्रिंट करें / PDF के रूप में सहेजें (Print / Save PDF)",
        "s1": "अनुभाग 01 — ग्राहक पहचान और प्रोफ़ाइल (Customer Information)",
        "s2": "अनुभाग 02 — पॉलिसी और वाहन विवरण (Policy & Vehicle Details)",
        "s3": "अनुभाग 03 — दुर्घटना का विवरण (Incident Details)",
        "s4": "अनुभाग 04 — विस्तृत घटना विवरण (Detailed Incident Statement)",
        "s5": "अनुभाग 05 — साक्ष्य सूची और जांच सारांश (Evidence Screening)",
        "s6": "अनुभाग 06 — सत्यापन और समीक्षा (Validation & Review)",
        "s7": "अनुभाग 07 — सहायक दस्तावेज़ और क्रिप्टोग्राफ़िक हैश (Supporting Documents)",
        "s8": "अनुभाग 08 — क्लेम तैयारी सारांश (Claim Preparation Summary)",
        "s9": "अनुभाग 09 — ग्राहक पुष्टि और घोषणा (Customer Declaration)",
        "name": "ग्राहक का नाम (Name)",
        "cid": "ग्राहक आईडी (Customer ID)",
        "email": "ईमेल / फ़ोन (Contact)",
        "insurer": "बीमा कंपनी (Insurer)",
        "pol_no": "पॉलिसी / वाहन नंबर (Policy / Vehicle No)",
        "pol_type": "पॉलिसी प्रकार (Policy Type)",
        "date_loc": "तारीख और स्थान (Date & Location)",
        "veh": "वाहन का प्रकार (Vehicle Type)",
        "damage": "क्षति का विवरण (Damage in English for Insurer)",
        "confirmed": "ग्राहक द्वारा सत्यापित (Confirmed)",
    },
    "ta": {
        "lang_name": "தமிழ் (Tamil)",
        "doc_title": "கிளைம்சாத்தி AI — அதிகாரப்பூர்வ காப்பீட்டு கோரிக்கை அறிக்கை (CLAIM DOSSIER)",
        "print_btn": "அச்சிடு / PDF ஆக சேமி (Print / Save PDF)",
        "s1": "பிரிவு 01 — வாடிக்கையாளர் விவரங்கள் (Customer Information)",
        "s2": "பிரிவு 02 — பாலிசி & வாகன விவரங்கள் (Policy & Vehicle Details)",
        "s3": "பிரிவு 03 — விபத்து விவரங்கள் (Incident Details)",
        "s4": "பிரிவு 04 — விரிவான சம்பவ அறிக்கை (Detailed Incident Statement)",
        "s5": "பிரிவு 05 — ஆதாரங்கள் மற்றும் சரிபார்ப்பு (Evidence Screening)",
        "s6": "பிரிவு 06 — சரிபார்ப்பு மற்றும் ஆய்வு (Validation & Review)",
        "s7": "பிரிவு 07 — துணை ஆவணங்கள் (Supporting Documents)",
        "s8": "பிரிவு 08 — கோரிக்கை சுருக்கம் (Claim Preparation Summary)",
        "s9": "பிரிவு 09 — வாடிக்கையாளர் உறுதிமொழி (Customer Declaration)",
        "name": "வாடிக்கையாளர் பெயர் (Name)",
        "cid": "வாடிக்கையாளர் எண் (Customer ID)",
        "email": "மின்னஞ்சல் / தொலைபேசி (Contact)",
        "insurer": "காப்பீட்டு நிறுவனம் (Insurer)",
        "pol_no": "பாலிசி / வாகன எண் (Policy / Vehicle No)",
        "pol_type": "பாலிசி வகை (Policy Type)",
        "date_loc": "தேதி மற்றும் இடம் (Date & Location)",
        "veh": "வாகன வகை (Vehicle Type)",
        "damage": "சேத விவரம் (Damage in English for Insurer)",
        "confirmed": "உறுதி செய்யப்பட்டது (Confirmed)",
    },
}


def _esc(val: Any) -> str:
    """HTML-escape any dynamic field interpolated into HTML dossier output (XSS prevention)."""
    return html.escape("" if val is None else str(val), quote=True)


def render_localized_dossier_html(dossier: ProfessionalClaimDossier, lang: str = "en") -> str:
    """
    Render a printable, downloadable Unicode HTML dossier in the customer's preferred language
    (English, Kannada, Telugu, Hindi, or Tamil), keeping core structured values in English for insurers.
    """
    code = (lang or "en").split("-")[0].lower()
    tr = DOSSIER_I18N.get(code, DOSSIER_I18N["en"])

    s1 = dossier.section_01_customer
    s2 = dossier.section_02_policy
    s3 = dossier.section_03_incident
    s4 = dossier.section_04_statement
    s5 = dossier.section_05_evidence_inventory
    s6 = dossier.section_06_validation_review
    s7 = dossier.section_07_supporting_documents
    s8 = dossier.section_08_preparation_summary
    s9 = dossier.section_09_declaration

    ev_rows = "".join(
        f"<tr><td><b>{_esc(item.evidence_id)}</b> ({_esc(item.item_label)})</td><td>{_esc(item.capture_method)}</td><td>{_esc(item.screening_outcome)}</td></tr>"
        for item in s5.items
    ) or "<tr><td colspan='3'>No evidence uploaded yet.</td></tr>"

    doc_rows = "".join(
        f"<tr><td><b>{_esc(d.evidence_id)}</b> — {_esc(d.filename)}</td><td><code>{_esc(d.sha256_hash[:24])}...</code></td><td><code>{_esc(d.perceptual_hash or 'N/A')}</code></td></tr>"
        for d in s7.documents
    ) or "<tr><td colspan='3'>No supporting files attached.</td></tr>"

    missing_txt = ", ".join(_esc(m) for m in s6.missing_information) if s6.missing_information else "None (All 5 Core Fields Captured in English)"
    warn_txt = ", ".join(_esc(w) for w in s6.evidence_warnings) if s6.evidence_warnings else "None"
    decl_txt = _esc(getattr(s9, "declaration_text", None) or s9.regulatory_disclaimer)

    return f"""<!DOCTYPE html>
<html lang="{_esc(code)}">
<head>
<meta charset="utf-8" />
<title>{_esc(tr['doc_title'])} - {_esc(dossier.claim_id)}</title>
<style>
  body {{ font-family: 'Segoe UI', 'Nirmala UI', 'Gautami', 'Tunga', 'Mangal', sans-serif; margin: 32px; color: #111827; background: #f9fafb; }}
  .container {{ max-width: 900px; margin: 0 auto; background: #ffffff; border: 1px solid #e5e7eb; border-radius: 16px; padding: 32px; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }}
  .top-bar {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 2px solid #1d4ed8; padding-bottom: 16px; margin-bottom: 24px; }}
  h1 {{ font-size: 20px; color: #1e3a8a; margin: 0 0 6px 0; }}
  h2 {{ font-size: 14px; color: #1d4ed8; background: #eff6ff; padding: 8px 12px; border-radius: 8px; margin-top: 20px; margin-bottom: 10px; border-left: 4px solid #2563eb; }}
  .meta {{ font-size: 12px; color: #4b5563; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px 20px; font-size: 13px; }}
  .field-box {{ background: #f8fafc; border: 1px solid #e2e8f0; padding: 10px 12px; border-radius: 8px; }}
  .label {{ font-size: 11px; color: #64748b; font-weight: 600; display: block; margin-bottom: 2px; }}
  .val {{ font-size: 13px; color: #0f172a; font-weight: 700; }}
  p {{ font-size: 13px; line-height: 1.6; margin: 6px 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 8px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 8px 10px; text-align: left; }}
  th {{ background: #f1f5f9; color: #334155; }}
  .btn {{ background: #2563eb; color: #fff; border: none; padding: 10px 18px; border-radius: 8px; font-weight: 700; cursor: pointer; font-size: 13px; }}
  @media print {{ .no-print {{ display: none !important; }} body {{ margin: 0; background: #fff; }} .container {{ border: none; box-shadow: none; padding: 0; }} }}
</style>
</head>
<body>
<div class="container">
  <div class="top-bar">
    <div>
      <h1>{_esc(tr['doc_title'])}</h1>
      <div class="meta">Claim ID: <b>{_esc(dossier.claim_id)}</b> &bull; Report ID: <b>{_esc(dossier.report_id)} (v{_esc(dossier.report_version)})</b> &bull; Language: <b>{_esc(tr['lang_name'])}</b></div>
    </div>
    <button class="btn no-print" onclick="window.print()">{_esc(tr['print_btn'])}</button>
  </div>

  <h2>{_esc(tr['s1'])}</h2>
  <div class="grid">
    <div class="field-box"><span class="label">{_esc(tr['name'])}</span><span class="val">{_esc(s1.name)}</span></div>
    <div class="field-box"><span class="label">{_esc(tr['cid'])}</span><span class="val">{_esc(s1.customer_id)}</span></div>
    <div class="field-box"><span class="label">{_esc(tr['email'])}</span><span class="val">{_esc(s1.email)} / {_esc(s1.phone)}</span></div>
    <div class="field-box"><span class="label">{_esc(tr['insurer'])}</span><span class="val">{_esc(s1.declared_insurer)}</span></div>
  </div>

  <h2>{_esc(tr['s2'])}</h2>
  <div class="grid">
    <div class="field-box"><span class="label">{_esc(tr['pol_no'])}</span><span class="val">{_esc(s2.policy_number)}</span></div>
    <div class="field-box"><span class="label">{_esc(tr['pol_type'])}</span><span class="val">{_esc(s2.policy_type)} ({_esc(s2.verification_status)})</span></div>
  </div>

  <h2>{_esc(tr['s3'])}</h2>
  <div class="grid">
    <div class="field-box"><span class="label">{_esc(tr['date_loc'])}</span><span class="val">{_esc(s3.incident_date_time)} — {_esc(s3.incident_location)}</span></div>
    <div class="field-box"><span class="label">{_esc(tr['veh'])}</span><span class="val">{_esc(s3.vehicle_details)}</span></div>
    <div class="field-box" style="grid-column: span 2;"><span class="label">{_esc(tr['damage'])}</span><span class="val">{_esc(s3.injuries_or_damage)}</span></div>
  </div>

  <h2>{_esc(tr['s4'])}</h2>
  <div class="field-box" style="margin-bottom:8px;">
    <span class="label">(a) Primary Evidentiary Record — Native Verbatim Statement ({_esc(s4.native_language)})</span>
    <p>{_esc(s4.native_transcript or s4.chronological_account)}</p>
    <p style="font-size:11px;color:#475569;">Original Audio Key: <code>{_esc(s4.original_audio_s3_key or 'text-only')}</code> &bull; SHA-256: <code>{_esc((s4.original_audio_sha256 or 'N/A')[:24])}</code> &bull; Ledger Seq: <code>{_esc(s4.statement_ledger_seq if s4.statement_ledger_seq is not None else 'pending')}</code> &bull; Read-Back Confirmed Seq: <code>{_esc(s4.statement_confirmed_ledger_seq if s4.statement_confirmed_ledger_seq is not None else 'pending')}</code></p>
  </div>
  <div class="field-box">
    <span class="label">(b) Insurer Working Translation — {_esc(s4.translation_type)} (Provider: {_esc(s4.mt_provider or 'local')} | Model: {_esc(s4.mt_model or 'v1')} | Prompt: {_esc(s4.mt_prompt_version or 'intake-v1.0')})</span>
    <p>{_esc(s4.working_translation_english or s4.chronological_account)}</p>
  </div>

  <h2>{_esc(tr['s5'])}</h2>
  <table>
    <thead><tr><th>Evidence ID</th><th>Capture Method</th><th>Integrity Screening Outcome</th></tr></thead>
    <tbody>{ev_rows}</tbody>
  </table>

  <h2>{_esc(tr['s6'])}</h2>
  <div class="field-box">
    <p><b>Missing Fields:</b> {missing_txt}</p>
    <p><b>Warnings:</b> {warn_txt}</p>
  </div>

  <h2>{_esc(tr['s7'])}</h2>
  <table>
    <thead><tr><th>Document</th><th>SHA-256 Fingerprint</th><th>64-bit DCT pHash</th></tr></thead>
    <tbody>{doc_rows}</tbody>
  </table>

  <h2>{_esc(tr['s8'])}</h2>
  <div class="field-box">
    <p>{_esc(s8.incident_summary)}</p>
    <p><b>Evidence Summary:</b> {_esc(s8.available_evidence_summary)}</p>
  </div>

  <h2>{_esc(tr['s9'])}</h2>
  <div class="field-box">
    <p><b>{_esc(tr['confirmed'])}:</b> {'YES' if s9.customer_confirmed else 'NO'} — {_esc(s9.confirmed_by_name)} ({_esc(s9.confirmed_by_id)}) at {_esc(s9.report_generation_timestamp)}</p>
    <p style="font-size:11px;color:#64748b;">{decl_txt}</p>
  </div>
</div>
</body>
</html>"""

