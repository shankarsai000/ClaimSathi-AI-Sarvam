"""
5-Stage Local Evidence Intelligence & Fraud-Risk Screening Pipeline Orchestrator.

Pipeline Flow:
  Stage 1: File Integrity & Untouched Original Preservation (short-circuits to REJECT on failure)
  Stage 2: EXIF Metadata & C2PA/XMP Provenance Analysis (supporting signal only)
  Stage 3A: General Vehicle Presence & Category Detection (TorchVision Faster R-CNN MobileNetV3-Large FPN, BSD-3-Clause)
  Stage 3B: Part-Level Vehicle Damage Detection (MobileNetV3-Small BSD-3-Clause + OpenCV Apache-2.0, pluggable D-FINE/YOLOX ONNX)
  Stage 4: Spoof & Synthetic-Media Screening (EfficientNetV2-S @ 384x384)
  Stage 5: Probabilistic Risk Aggregation (PASS / REVIEW / REJECT, including 2W/4W Mismatch REJECT)
"""

import asyncio
import io
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import uuid4

from PIL import Image, ImageFilter

from ..database import save_evidence_verification
from ..storage import get_storage_service
from .cost_estimator import estimate_damage_cost
from .damage_detection.backends import get_active_vision_model_provenance
from .damage_detection.detector import run_stage3b_damage_detection
from .damage_detection.vehicle_aggregator import aggregate_vehicle_level_damages
from .preprocessing.file_integrity import run_stage1_file_integrity
from .preprocessing.metadata_provenance import run_stage2_metadata_provenance
from .risk_engine.aggregator import MULTI_VEHICLE_CONF_THRESHOLD, aggregate_risk
from .spoof_detection.classifier import run_stage4_spoof_screening
from .vehicle_detection.detector import (
    normalize_vehicle_type,
    run_stage3a_vehicle_detection,
)
from .vehicle_identity import verify_vehicle_identity_binding, verify_vehicle_identity_binding_async


def compute_image_quality_metrics(image_bytes: bytes) -> Dict[str, Any]:
    """Pure-Pillow quality check for low-light, blur (Laplacian variance), glare, and noise."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            gray = img.convert("L").resize((160, 120), Image.Resampling.BILINEAR)
            pixels = gray.tobytes()
            n = max(1, len(pixels))
            mean_luma = sum(pixels) / n
            glare_ratio = sum(1 for p in pixels if p >= 245) / n
            lap = gray.filter(ImageFilter.Kernel((3, 3), [0, 1, 0, 1, -4, 1, 0, 1, 0], scale=1, offset=128))
            lap_bytes = lap.tobytes()
            lap_vals = [v - 128 for v in lap_bytes]
            lap_mean = sum(lap_vals) / max(1, len(lap_vals))
            blur_variance = sum((v - lap_mean) ** 2 for v in lap_vals) / max(1, len(lap_vals))
            hf_std = math.sqrt(max(0.0, blur_variance))
            return {
                "mean_luma": round(mean_luma, 2),
                "blur_variance": round(blur_variance, 2),
                "glare_ratio": round(glare_ratio, 4),
                "high_freq_std": round(hf_std, 2),
                "low_light": mean_luma < 55.0,
                "blurry": blur_variance < 35.0,
                "glare": glare_ratio > 0.25,
                "noisy": hf_std > 45.0 and mean_luma < 80.0,
            }
    except Exception:
        return {
            "mean_luma": 128.0,
            "blur_variance": 100.0,
            "glare_ratio": 0.0,
            "high_freq_std": 10.0,
            "low_light": False,
            "blurry": False,
            "glare": False,
            "noisy": False,
        }


class EvidenceVerificationPipeline:
    """Orchestrates local 5-stage image verification, 2W/4W mismatch screening, vehicle identity, and INR cost band."""

    async def verify_bytes(
        self,
        file_bytes: bytes,
        filename: str,
        claimed_vehicle_type: str = "four_wheeler",
        vehicle_make_model: Optional[str] = None,
        claimed_registration: Optional[str] = None,
        storage_dir: Optional[Path] = None,
        persist: bool = True,
        organisation_id: str = "ORG-DEFAULT",
        created_by_user_id: str = "USR-100001",
        evidence_id: Optional[str] = None,
        existing_storage_ref: Optional[Dict[str, Any]] = None,
        working_copy_bytes: Optional[bytes] = None,
        working_copy_ref: Optional[Dict[str, Any]] = None,
        shot_role: Optional[str] = None,
        parent_wide_evidence_id: Optional[str] = None,
        parent_wide_verified: bool = False,
        capture_source: str = "gallery_upload",
        delayed_upload: bool = False,
        upload_delay_seconds: Optional[int] = None,
        claim_id: Optional[str] = None,
        incident_location: Optional[str] = None,
        incident_date: Optional[str] = None,
        client_geo_lat: Optional[float] = None,
        client_geo_lon: Optional[float] = None,
        captured_at_client: Optional[str] = None,
        device_user_agent: Optional[str] = None,
        session_devices: Optional[list] = None,
        prior_fingerprints: Optional[list] = None,
        require_plate_anpr: bool = False,
    ) -> Dict[str, Any]:
        started = time.perf_counter()
        verification_id = str(uuid4())
        created_at = datetime.now(timezone.utc).isoformat()
        clean_filename = Path((filename or "upload.jpg").replace("\\", "/")).name or "upload.jpg"
        normalized_claimed = normalize_vehicle_type(claimed_vehicle_type)

        # Stage 1: File Integrity & Untouched Preservation
        stage1 = await asyncio.to_thread(
            run_stage1_file_integrity,
            file_bytes,
            clean_filename,
            storage_dir=storage_dir,
            organisation_id=organisation_id or "ORG-DEFAULT",
            evidence_id=evidence_id or verification_id,
            existing_storage_ref=existing_storage_ref,
        )

        if not stage1["stage1_passed"]:
            stage5 = aggregate_risk(
                stage1=stage1,
                claimed_vehicle_type=normalized_claimed,
                shot_role=shot_role,
                parent_wide_evidence_id=parent_wide_evidence_id,
                parent_wide_verified=parent_wide_verified,
                capture_source=capture_source,
                delayed_upload=delayed_upload,
                upload_delay_seconds=upload_delay_seconds,
            )
            quarantine_key: Optional[str] = None
            if persist and stage5.get("quarantined"):
                try:
                    qref = await get_storage_service().put_quarantined_evidence(
                        org_id=organisation_id or "ORG-DEFAULT",
                        claim_id=claim_id or "intake",
                        evidence_id=evidence_id or verification_id,
                        filename=clean_filename,
                        data_bytes=file_bytes,
                    )
                    quarantine_key = qref.key
                except Exception:
                    quarantine_key = None
            cost_estimate = estimate_damage_cost(
                [],
                decision=stage5["decision"],
                vehicle_make_model=vehicle_make_model,
                claimed_vehicle_type=normalized_claimed,
            )
            vehicle_identity = verify_vehicle_identity_binding(
                file_bytes=file_bytes,
                filename=clean_filename,
                claimed_registration=claimed_registration,
            )
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            active_model_prov = get_active_vision_model_provenance()
            result = {
                "id": verification_id,
                "organisation_id": organisation_id or "ORG-DEFAULT",
                "created_by_user_id": created_by_user_id or "USR-100001",
                "evidence_id": evidence_id,
                "filename": clean_filename,
                "sha256": stage1["sha256"],
                "decision": stage5["decision"],
                "verdict_meaning": stage5.get("verdict_meaning", "NOT_USABLE_AS_EVIDENCE"),
                "quarantined": bool(stage5.get("quarantined", True)),
                "quarantine_reason_code": stage5.get("quarantine_reason_code"),
                "quarantine_storage_key": quarantine_key,
                "fast_track_eligible": False,
                "fast_track_block_reasons": stage5.get("fast_track_block_reasons", []),
                "retake_prompt": stage5.get("retake_prompt"),
                "claimed_vehicle_type": normalized_claimed,
                "detected_vehicle_category": "unknown",
                "vehicle_category_mismatch": False,
                "spoof_risk": 0.0,
                "predicted_spoof_class": "stage1_rejected",
                "vehicle_detected": False,
                "damage_count": 0,
                "context_valid": False,
                "reasons": stage5["reasons"],
                "cost_estimate": cost_estimate,
                "vehicle_identity": vehicle_identity,
                "model_provenance": active_model_prov,
                "vehicle_level_damages": aggregate_vehicle_level_damages([], claim_id=claim_id),
                "stage_results": {
                    "claimed_vehicle_type": normalized_claimed,
                    "detected_vehicle_category": "unknown",
                    "vehicle_category_mismatch": False,
                    "shot_role": shot_role,
                    "parent_wide_evidence_id": parent_wide_evidence_id,
                    "capture_source": capture_source,
                    "delayed_upload": delayed_upload,
                    "model_provenance": active_model_prov,
                    "stage1_integrity": stage1,
                    "stage2_metadata": None,
                    "stage3a_vehicle": None,
                    "stage3b_damage": None,
                    "stage4_spoof": None,
                    "stage5_risk": stage5,
                    "cost_estimate": cost_estimate,
                    "vehicle_identity": vehicle_identity,
                },
                "storage_bucket": stage1.get("storage_bucket"),
                "storage_key": stage1.get("storage_key"),
                "object_version_id": stage1.get("object_version_id"),
                "object_lock_mode": stage1.get("object_lock_mode"),
                "object_lock_retain_until": stage1.get("object_lock_retain_until"),
                "erasure_status": "active",
                "processing_time_ms": elapsed_ms,
                "created_at": created_at,
            }
            if persist:
                await save_evidence_verification(result)
                try:
                    from ..ledger import append_ledger_event

                    await append_ledger_event(
                        organisation_id=organisation_id or "ORG-DEFAULT",
                        claim_id=claim_id,
                        event_type="evidence_quarantined",
                        actor_id=created_by_user_id or "system",
                        payload={
                            "evidence_id": evidence_id or verification_id,
                            "filename": clean_filename,
                            "sha256": stage1["sha256"],
                            "quarantine_reason_code": stage5.get("quarantine_reason_code"),
                            "quarantine_storage_key": quarantine_key,
                            "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
                        },
                    )
                except Exception:
                    pass
            return result

        # Stage 2: Metadata & Provenance (inspected safely on untouched original)
        stage2 = run_stage2_metadata_provenance(file_bytes)

        # S2.9: Use stripped, re-encoded clean RGB PNG working copy for ALL ML/OCR inference
        inference_bytes = working_copy_bytes
        if inference_bytes is None:
            from .preprocessing.image_sanitizer import reencode_clean_rgb_working_copy
            from ..config import get_settings

            settings = get_settings()
            inference_bytes, _, _ = await asyncio.to_thread(
                reencode_clean_rgb_working_copy,
                file_bytes,
                max_pixels=int(settings.max_image_pixels),
                max_dimension=int(settings.max_image_dimension),
            )
        stage1["working_copy_sanitized"] = True
        if working_copy_ref:
            stage1["working_copy_ref"] = working_copy_ref

        # Stage 3A & 3B: Vehicle Category & Dual Damage Validation (offloaded from event loop)
        stage3_vehicle = await asyncio.to_thread(run_stage3a_vehicle_detection, inference_bytes)
        stage3a_category = stage3_vehicle.get("detected_vehicle_category", "unknown")

        stage3_damage = await asyncio.to_thread(
            run_stage3b_damage_detection,
            file_bytes=inference_bytes,
            claimed_vehicle_type=normalized_claimed,
            stage3a_category=stage3a_category,
            stage3a_four_wheeler_conf=float(stage3_vehicle.get("four_wheeler_max_confidence", 0.0)),
            stage3a_two_wheeler_conf=float(stage3_vehicle.get("two_wheeler_max_confidence", 0.0)),
            stage3a_vehicle_detected=bool(stage3_vehicle.get("vehicle_detected", False)),
            stage3a_person_detected=bool(stage3_vehicle.get("person_detected", False)),
            stage3a_non_vehicle_subject_detected=bool(stage3_vehicle.get("non_vehicle_subject_detected", False)),
            stage3a_person_bboxes=stage3_vehicle.get("person_bboxes") or [],
            stage3a_vehicle_bboxes=[d["bbox"] for d in stage3_vehicle.get("detections", []) if "bbox" in d],
        )
        detected_vehicle_category = stage3_damage.get("resolved_vehicle_category", stage3a_category)
        image_quality = compute_image_quality_metrics(inference_bytes)

        is_multi_vehicle_scene = (
            float(stage3_vehicle.get("two_wheeler_max_confidence", 0.0)) >= MULTI_VEHICLE_CONF_THRESHOLD
            and float(stage3_vehicle.get("four_wheeler_max_confidence", 0.0)) >= MULTI_VEHICLE_CONF_THRESHOLD
        )

        vehicle_category_mismatch = bool(
            not is_multi_vehicle_scene
            and detected_vehicle_category in ("two_wheeler", "four_wheeler")
            and detected_vehicle_category != normalized_claimed
        )

        # Context is valid if the claimed vehicle category or its active damage detector found a match
        same_category_vehicle_detected = bool(
            stage3_vehicle.get("vehicle_detected", False)
            and (
                stage3a_category == normalized_claimed
                or stage3a_category == "unknown"
            )
        )
        context_valid = bool(
            same_category_vehicle_detected
            or stage3_damage.get("damage_detected", False)
        )

        # Stage 4: EfficientNetV2-S Spoof Screening (offloaded from event loop)
        stage4_spoof = await asyncio.to_thread(
            run_stage4_spoof_screening,
            inference_bytes,
            claimed_vehicle_type=normalized_claimed,
        )

        # Stage 5: Risk Aggregation (S3.4 close-up exemption + S3.5 REVIEW-first & quarantine policy)
        stage5 = aggregate_risk(
            stage1=stage1,
            stage2=stage2,
            stage3_vehicle=stage3_vehicle,
            stage3_damage=stage3_damage,
            context_valid=context_valid,
            stage4_spoof=stage4_spoof,
            claimed_vehicle_type=normalized_claimed,
            detected_vehicle_category=detected_vehicle_category,
            vehicle_category_mismatch=vehicle_category_mismatch,
            shot_role=shot_role,
            parent_wide_evidence_id=parent_wide_evidence_id,
            parent_wide_verified=parent_wide_verified,
            capture_source=capture_source,
            delayed_upload=delayed_upload,
            upload_delay_seconds=upload_delay_seconds,
            image_quality=image_quality,
        )

        # Track A: Make/Model Tiered INR Cost Estimator & Pixel-Level Vehicle Identity Binding
        # OCR runs strictly on stripped clean working copy; regex metadata scan inspects untouched bytes safely
        vehicle_identity = await verify_vehicle_identity_binding_async(
            file_bytes=inference_bytes,
            filename=clean_filename,
            claimed_registration=claimed_registration,
            exif_metadata=stage2,
            run_visual_ocr=bool(claimed_registration),
            metadata_bytes=file_bytes,
        )

        # Escalate PASS -> REVIEW if detected physical plate conflicts with claimed registration
        if vehicle_identity.get("plate_match_status") == "MISMATCH_FLAGGED":
            stage5_reasons = list(stage5.get("reasons") or [])
            if "VEHICLE_REGISTRATION_PLATE_MISMATCH" not in stage5_reasons:
                stage5_reasons.append("VEHICLE_REGISTRATION_PLATE_MISMATCH")
            stage5["reasons"] = stage5_reasons
            if stage5.get("decision") == "PASS":
                stage5["decision"] = "REVIEW"
                stage5["requires_human_review"] = True

        # S3.6 & S3.7: Multi-modal binding signals & multi-hash + vector near-duplicate search
        from ..config import get_settings as _get_cfg
        from .binding_signals import evaluate_binding_signals
        from .duplicate_search import (
            compute_image_fingerprints,
            find_near_duplicates,
            get_claim_device_fingerprints,
            match_fingerprints_in_memory,
            store_evidence_fingerprint,
        )

        _cfg = _get_cfg()
        fp_bundle = compute_image_fingerprints(inference_bytes, sha256_override=stage1["sha256"])
        if prior_fingerprints is not None:
            duplicate_search = match_fingerprints_in_memory(
                fp_bundle,
                prior_fingerprints,
                phash_max=int(_cfg.dup_phash_max_hamming),
                dhash_max=int(_cfg.dup_dhash_max_hamming),
                whash_max=int(_cfg.dup_whash_max_hamming),
                cosine_min=float(_cfg.dup_embedding_cosine_threshold),
                center_crop_cosine_min=float(_cfg.dup_center_crop_cosine_threshold),
                exclude_evidence_id=evidence_id,
            )
            duplicate_search["vector_backend"] = "in_memory"
        elif persist and claim_id:
            try:
                duplicate_search = await find_near_duplicates(
                    organisation_id=organisation_id or "ORG-DEFAULT",
                    query_fp=fp_bundle,
                    exclude_evidence_id=evidence_id,
                )
            except Exception:
                duplicate_search = {"matched": False, "reason_code": None, "vector_backend": "unavailable"}
        else:
            duplicate_search = {"matched": False, "reason_code": None, "vector_backend": "skipped"}

        eff_session_devices = session_devices
        if eff_session_devices is None and persist and claim_id:
            try:
                eff_session_devices = await get_claim_device_fingerprints(
                    organisation_id or "ORG-DEFAULT", claim_id
                )
            except Exception:
                eff_session_devices = []

        cap_ts = captured_at_client or (stage2 or {}).get("DateTimeOriginal") or (stage2 or {}).get("DateTime")
        binding_signals = evaluate_binding_signals(
            ocr_plate=vehicle_identity.get("detected_plate_candidate"),
            claimed_plate=claimed_registration,
            shot_role=shot_role,
            require_plate_anpr=require_plate_anpr,
            incident_location=incident_location,
            capture_lat=client_geo_lat,
            capture_lon=client_geo_lon,
            max_location_radius_km=float(_cfg.max_location_radius_km),
            incident_date=incident_date,
            capture_timestamp=cap_ts,
            delayed_upload=delayed_upload,
            upload_delay_seconds=upload_delay_seconds,
            max_before_hours=int(_cfg.max_capture_before_incident_hours),
            max_after_days=int(_cfg.max_capture_after_incident_days),
            exif_metadata=stage2,
            user_agent=device_user_agent,
            session_devices=eff_session_devices,
        )

        # Escalate PASS -> REVIEW (never REJECT) on binding mismatches or near-duplicate matches
        stage5_reasons = list(stage5.get("reasons") or [])
        for rcode in binding_signals.get("review_reasons") or []:
            if rcode not in stage5_reasons:
                stage5_reasons.append(rcode)
        if duplicate_search.get("matched") and duplicate_search.get("reason_code"):
            dcode = str(duplicate_search["reason_code"])
            if dcode not in stage5_reasons:
                stage5_reasons.append(dcode)
        stage5["reasons"] = stage5_reasons
        if (binding_signals.get("requires_human_review") or duplicate_search.get("matched")) and stage5.get("decision") == "PASS":
            stage5["decision"] = "REVIEW"
            stage5["verdict_meaning"] = "HUMAN_REVIEW_REQUIRED"
            stage5["requires_human_review"] = True
            stage5["fast_track_eligible"] = False

        cost_estimate = estimate_damage_cost(
            damages=stage3_damage.get("detections", []),
            decision=stage5["decision"],
            vehicle_make_model=vehicle_make_model,
            claimed_vehicle_type=normalized_claimed,
        )

        quarantine_key: Optional[str] = None
        if persist and stage5.get("quarantined"):
            try:
                qref = await get_storage_service().put_quarantined_evidence(
                    org_id=organisation_id or "ORG-DEFAULT",
                    claim_id=claim_id or "intake",
                    evidence_id=evidence_id or verification_id,
                    filename=clean_filename,
                    data_bytes=file_bytes,
                )
                quarantine_key = qref.key
            except Exception:
                quarantine_key = None

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        active_model_prov = get_active_vision_model_provenance()
        vehicle_level_damages = aggregate_vehicle_level_damages(
            [
                {
                    "evidence_id": evidence_id or verification_id,
                    "view_angle": shot_role or "primary",
                    "detections": stage3_damage.get("detections", []),
                }
            ],
            claim_id=claim_id,
        )
        result = {
            "id": verification_id,
            "organisation_id": organisation_id or "ORG-DEFAULT",
            "created_by_user_id": created_by_user_id or "USR-100001",
            "evidence_id": evidence_id,
            "filename": clean_filename,
            "sha256": stage1["sha256"],
            "decision": stage5["decision"],
            "verdict_meaning": stage5.get("verdict_meaning"),
            "quarantined": bool(stage5.get("quarantined", False)),
            "quarantine_reason_code": stage5.get("quarantine_reason_code"),
            "quarantine_storage_key": quarantine_key,
            "fast_track_eligible": bool(stage5.get("fast_track_eligible", False)),
            "fast_track_block_reasons": stage5.get("fast_track_block_reasons", []),
            "retake_prompt": stage5.get("retake_prompt"),
            "claimed_vehicle_type": normalized_claimed,
            "detected_vehicle_category": detected_vehicle_category,
            "vehicle_category_mismatch": vehicle_category_mismatch,
            "spoof_risk": stage4_spoof["spoof_risk"],
            "predicted_spoof_class": stage4_spoof["predicted_class"],
            "vehicle_detected": bool(stage3_vehicle["vehicle_detected"]),
            "damage_count": int(stage3_damage["damage_count"]),
            "context_valid": context_valid,
            "reasons": stage5["reasons"],
            "cost_estimate": cost_estimate,
            "vehicle_identity": vehicle_identity,
            "binding_signals": binding_signals,
            "duplicate_search": duplicate_search,
            "model_provenance": active_model_prov,
            "vehicle_level_damages": vehicle_level_damages,
            "stage_results": {
                "claimed_vehicle_type": normalized_claimed,
                "detected_vehicle_category": detected_vehicle_category,
                "vehicle_category_mismatch": vehicle_category_mismatch,
                "shot_role": shot_role,
                "parent_wide_evidence_id": parent_wide_evidence_id,
                "capture_source": capture_source,
                "delayed_upload": delayed_upload,
                "image_quality": image_quality,
                "binding_signals": binding_signals,
                "duplicate_search": duplicate_search,
                "model_provenance": active_model_prov,
                "vehicle_level_damages": vehicle_level_damages,
                "stage1_integrity": stage1,
                "stage2_metadata": stage2,
                "stage3a_vehicle": stage3_vehicle,
                "stage3b_damage": stage3_damage,
                "stage4_spoof": stage4_spoof,
                "stage5_risk": stage5,
                "cost_estimate": cost_estimate,
                "vehicle_identity": vehicle_identity,
            },
            "storage_bucket": stage1.get("storage_bucket"),
            "storage_key": stage1.get("storage_key"),
            "object_version_id": stage1.get("object_version_id"),
            "object_lock_mode": stage1.get("object_lock_mode"),
            "object_lock_retain_until": stage1.get("object_lock_retain_until"),
            "erasure_status": "active",
            "processing_time_ms": elapsed_ms,
            "created_at": created_at,
        }

        if persist:
            await save_evidence_verification(result)
            if claim_id:
                try:
                    await store_evidence_fingerprint(
                        evidence_id=evidence_id or verification_id,
                        organisation_id=organisation_id or "ORG-DEFAULT",
                        claim_id=claim_id,
                        fp_bundle=fp_bundle,
                        device_fp=binding_signals.get("device", {}).get("current_device"),
                    )
                except Exception:
                    pass
            try:
                from ..ledger import append_ledger_event

                await append_ledger_event(
                    organisation_id=organisation_id or "ORG-DEFAULT",
                    claim_id=claim_id,
                    event_type="evidence_quarantined" if stage5.get("quarantined") else "evidence_verdict",
                    actor_id=created_by_user_id or "system",
                    payload={
                        "evidence_id": evidence_id or verification_id,
                        "verification_id": verification_id,
                        "decision": stage5["decision"],
                        "verdict_meaning": stage5.get("verdict_meaning"),
                        "quarantine_reason_code": stage5.get("quarantine_reason_code"),
                        "sha256": stage1["sha256"],
                        "shot_role": shot_role,
                        "capture_source": capture_source,
                        "delayed_upload": delayed_upload,
                        "model_provenance": {
                            k: {
                                "model_version": v["model_version"],
                                "weights_sha256": v["weights_sha256"],
                                "licence": v["licence"],
                            }
                            for k, v in active_model_prov.items()
                        },
                    },
                )
            except Exception:
                pass

        return result


_pipeline_instance: Optional[EvidenceVerificationPipeline] = None


def get_verification_pipeline() -> EvidenceVerificationPipeline:
    global _pipeline_instance
    if _pipeline_instance is None:
        _pipeline_instance = EvidenceVerificationPipeline()
    return _pipeline_instance


async def verify_evidence_image(
    file_bytes: bytes,
    filename: str,
    claimed_vehicle_type: str = "four_wheeler",
    vehicle_make_model: Optional[str] = None,
    claimed_registration: Optional[str] = None,
    storage_dir: Optional[Path] = None,
    persist: bool = True,
    organisation_id: str = "ORG-DEFAULT",
    created_by_user_id: str = "USR-100001",
    shot_role: Optional[str] = None,
    parent_wide_evidence_id: Optional[str] = None,
    parent_wide_verified: bool = False,
    capture_source: str = "gallery_upload",
    delayed_upload: bool = False,
    upload_delay_seconds: Optional[int] = None,
    claim_id: Optional[str] = None,
    incident_location: Optional[str] = None,
    incident_date: Optional[str] = None,
    client_geo_lat: Optional[float] = None,
    client_geo_lon: Optional[float] = None,
    captured_at_client: Optional[str] = None,
    device_user_agent: Optional[str] = None,
    session_devices: Optional[list] = None,
    prior_fingerprints: Optional[list] = None,
    require_plate_anpr: bool = False,
) -> Dict[str, Any]:
    """Convenience helper to run the full 5-stage local evidence pipeline."""
    return await get_verification_pipeline().verify_bytes(
        file_bytes=file_bytes,
        filename=filename,
        claimed_vehicle_type=claimed_vehicle_type,
        vehicle_make_model=vehicle_make_model,
        claimed_registration=claimed_registration,
        storage_dir=storage_dir,
        persist=persist,
        organisation_id=organisation_id,
        created_by_user_id=created_by_user_id,
        shot_role=shot_role,
        parent_wide_evidence_id=parent_wide_evidence_id,
        parent_wide_verified=parent_wide_verified,
        capture_source=capture_source,
        delayed_upload=delayed_upload,
        upload_delay_seconds=upload_delay_seconds,
        claim_id=claim_id,
        incident_location=incident_location,
        incident_date=incident_date,
        client_geo_lat=client_geo_lat,
        client_geo_lon=client_geo_lon,
        captured_at_client=captured_at_client,
        device_user_agent=device_user_agent,
        session_devices=session_devices,
        prior_fingerprints=prior_fingerprints,
        require_plate_anpr=require_plate_anpr,
    )
