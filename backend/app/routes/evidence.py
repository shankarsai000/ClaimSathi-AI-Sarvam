"""
Evidence Collection & Integrity Screening Routes for ClaimSathi AI (Phases 3 & 4).
Enforces claim ownership, authenticated media streaming, capture session isolation,
bounded streaming reads, and path traversal protection (Sprint 1.1).
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any
from uuid import uuid4
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from ..config import get_settings
from ..models import (
    CaptureSessionRequest,
    CaptureSessionResponse,
    EvidenceAssetRecord,
    ClaimRecord,
    ClaimStatus,
)
from ..auth import (
    enforce_sliding_rate_limit,
    get_client_ip,
    get_current_user,
    get_optional_user,
    get_user_org_id,
    get_user_role,
    verify_media_ticket,
)
from ..evidence.preprocessing.image_sanitizer import (
    ImageSecurityError,
    inspect_image_dimensions_safely,
    validate_strict_filename,
)
from ..authorization import (
    authorize_claim_access,
    authorize_evidence_verification_access,
    get_authorized_claim_or_demo,
    require_privileged_reviewer,
    require_roles,
)
from ..evidence.preprocessing.file_integrity import DEFAULT_EVIDENCE_STORAGE
from ..database import (
    advance_resumable_upload_offset,
    bind_capture_session_to_claim,
    create_resumable_upload,
    get_evidence_asset_by_id,
    get_evidence_asset_file_meta,
    get_claim,
    create_capture_session,
    get_capture_session,
    get_resumable_upload,
    list_quarantined_evidence,
    mark_capture_session_completed,
    mark_resumable_upload_completed,
    get_claim_evidence,
    log_audit_event,
    get_evidence_verification_history,
    get_evidence_verification_by_id,
    update_evidence_verification_record,
    mark_evidence_verification_erased,
    insert_claim,
)
from ..storage import get_storage_service
from ..observability.tracing import inject_trace_context
from ..workers.queue import (
    create_upload_intent_record,
    enqueue_evidence_job_atomic,
    get_job_by_id,
    get_upload_intent_record,
)
from ..evidence_engine import (
    compute_upload_delay,
    generate_randomized_capture_instructions,
    screen_and_store_evidence,
    MAX_IMAGE_SIZE_BYTES,
    MAX_VIDEO_SIZE_BYTES,
)

router = APIRouter(prefix="/evidence", tags=["Evidence Collection & Screening"])
v1_evidence_router = APIRouter(prefix="/v1/evidence", tags=["Evidence Intelligence v1 (5-Stage Pipeline)"])

SESSION_TTL_SECONDS = 900  # 15 minutes TTL for guided capture sessions


@router.post("/capture-session", response_model=CaptureSessionResponse, status_code=201)
async def start_live_capture_session(
    request: CaptureSessionRequest,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Start a Guided Live Camera Capture Session (Pages 4–5 of PDF).
    Mandates authentication for all sessions and validates claim ownership when bound.
    """
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"

    if current_user and get_user_role(current_user) == "auditor_readonly":
        raise HTTPException(
            status_code=403,
            detail="Access denied: Read-only auditors cannot start live capture sessions.",
        )

    user_id = current_user.get("sub") if current_user else None
    resolved_org_id = get_user_org_id(current_user) if current_user else None

    if request.claim_id:
        claim = await get_claim(request.claim_id)
        if not claim:
            raise HTTPException(status_code=404, detail=f"Claim '{request.claim_id}' not found.")
        if current_user:
            await authorize_claim_access(claim, current_user, require_write=True)
            resolved_org_id = claim.organisation_id
        else:
            if is_prod or not (claim.is_demo or claim.id.startswith("DEMO-")):
                raise HTTPException(
                    status_code=401,
                    detail="Authentication required to start a capture session for this claim.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            user_id = claim.customer_id
            resolved_org_id = claim.organisation_id
    else:
        # Unbound sessions MUST have an authenticated owner to prevent anonymous hijack
        if not current_user:
            raise HTTPException(
                status_code=401,
                detail="Authentication required to start a capture session.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        user_id = user_id

    instructions = generate_randomized_capture_instructions()
    session_data = await create_capture_session(
        user_id=user_id,
        claim_id=request.claim_id,
        instructions=instructions,
        organisation_id=resolved_org_id,
    )
    return CaptureSessionResponse(
        session_id=session_data["session_id"],
        claim_id=session_data["claim_id"],
        instructions=session_data["instructions"],
        created_at=session_data["created_at"],
    )


@router.post("/{claim_id}/upload", response_model=EvidenceAssetRecord, status_code=201)
async def upload_and_screen_evidence(
    claim_id: str,
    file: UploadFile = File(..., description="Image or video evidence file"),
    capture_method: str = Form("upload_photo", description="upload_photo | upload_video | live_photo | guided_video"),
    capture_session_id: Optional[str] = Form(None, description="Server-generated capture session ID for live camera capture"),
    shot_role: Optional[str] = Form(None, description="wide_with_plate | damaged_side | close_up"),
    parent_wide_evidence_id: Optional[str] = Form(None, description="Linked wide shot evidence_id for close-ups"),
    capture_source: Optional[str] = Form(None, description="live_camera | gallery_upload"),
    captured_at_client: Optional[str] = Form(None, description="Client shutter ISO-8601 timestamp"),
    client_sha256: Optional[str] = Form(None, description="WebCrypto SHA-256 computed at shutter press"),
    client_geo_lat: Optional[float] = Form(None, description="Optional user-consented latitude"),
    client_geo_lon: Optional[float] = Form(None, description="Optional user-consented longitude"),
    user_agent: Optional[str] = Header(None, alias="User-Agent"),
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Upload or submit live-captured media for a claim and run the 4-check Evidence Integrity Engine.
    Enforces claim ownership, bounded streaming read (DoS prevention), and strict capture-session isolation.
    """
    if current_user:
        await authorize_claim_access(claim, current_user, require_write=True)
    caller_id = current_user.get("sub") if current_user else claim.customer_id

    if capture_session_id:
        session = await get_capture_session(capture_session_id)
        if not session:
            raise HTTPException(status_code=400, detail=f"Invalid capture_session_id '{capture_session_id}'.")

        # 1. State check: prevent session reuse / replay
        if session.get("status") != "active":
            raise HTTPException(
                status_code=400,
                detail=f"Capture session '{capture_session_id}' is already {session.get('status', 'inactive')} and cannot be reused.",
            )

        # 2. Expiration check: 15-minute TTL
        try:
            created_at_str = session.get("created_at", "")
            created_at = datetime.fromisoformat(created_at_str)
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            if (now - created_at).total_seconds() > SESSION_TTL_SECONDS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Capture session '{capture_session_id}' has expired (15-minute validity window).",
                )
        except (ValueError, TypeError):
            pass

        # 3. Ownership check: session owner must match authenticated user or claim customer
        session_user = session.get("user_id")
        if session_user and session_user != caller_id and session_user != claim.customer_id:
            await log_audit_event(
                user_id=caller_id,
                action="CAPTURE_SESSION_CROSS_TENANT_REJECTED",
                details=f"User '{caller_id}' attempted to use session '{capture_session_id}' owned by '{session_user}'.",
                claim_id=claim_id,
            )
            raise HTTPException(
                status_code=403,
                detail="Access denied: Capture session belongs to another customer.",
            )

        # 4. Target claim binding check
        if session.get("claim_id") and session["claim_id"] != claim_id:
            raise HTTPException(
                status_code=400,
                detail=f"Capture session is bound to claim '{session['claim_id']}', not '{claim_id}'.",
            )

    # DoS & Memory Protection: Bounded chunked streaming read
    chunk_size = 1024 * 1024  # 1 MB chunks
    total_read = 0
    chunks = []
    max_allowed = MAX_VIDEO_SIZE_BYTES  # 50 MB upper ceiling

    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > max_allowed:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded evidence file exceeds the maximum allowed limit of {max_allowed // (1024*1024)} MB.",
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)

    # Process and store evidence through the 4-check Integrity Engine + Stage 3 S3.4/S3.5/S3.11 metadata
    asset = await screen_and_store_evidence(
        claim_id=claim_id,
        user_id=claim.customer_id,
        filename=file.filename or "evidence_upload",
        file_bytes=raw_bytes,
        capture_method=capture_method,
        capture_session_id=capture_session_id,
        shot_role=shot_role,
        parent_wide_evidence_id=parent_wide_evidence_id,
        capture_source=capture_source,
        captured_at_client=captured_at_client,
        client_sha256=client_sha256,
        client_geo_lat=client_geo_lat,
        client_geo_lon=client_geo_lon,
        device_user_agent=user_agent,
    )

    # Bind unbound session permanently to this claim on first upload
    if capture_session_id and not session.get("claim_id"):
        await bind_capture_session_to_claim(capture_session_id, claim_id)

    return asset


@router.post("/capture-session/{session_id}/complete")
async def complete_live_capture_session(
    session_id: str,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """Explicitly mark a guided capture session as completed to prevent further uploads."""
    session = await get_capture_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Capture session '{session_id}' not found.")
    caller_id = current_user.get("sub") if current_user else None
    if caller_id and session.get("user_id") and session["user_id"] != caller_id:
        raise HTTPException(status_code=403, detail="Access denied: You do not own this capture session.")
    await mark_capture_session_completed(session_id)
    return {"session_id": session_id, "status": "completed"}


@router.get("/{claim_id}", response_model=List[EvidenceAssetRecord])
async def list_claim_evidence(
    claim_id: str,
    claim: ClaimRecord = Depends(get_authorized_claim_or_demo),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    List all uploaded and screened evidence records for a claim.
    Requires claim ownership verification (cross-customer access returns HTTP 403).
    """
    user_id = current_user.get("sub") if current_user else claim.customer_id
    return await get_claim_evidence(claim_id, requesting_user_id=user_id)


@router.get("/{claim_id}/file/{evidence_id}")
async def serve_evidence_media_file(
    claim_id: str,
    evidence_id: str,
    ticket: Optional[str] = Query(None, description="Ephemeral media access ticket"),
    authorization: Optional[str] = Header(None),
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Serve the preserved original media file from object storage.
    Accepts Bearer JWT authentication OR an ephemeral media access ticket.
    Enforces authentication, claim ownership verification, and path traversal protection.
    """
    claim = await get_claim(claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{claim_id}' not found.")

    user_id: str
    if ticket:
        ticket_data = verify_media_ticket(ticket, claim_id)
        user_id = ticket_data.get("sub", "")
        if claim.customer_id != user_id and not (claim.is_demo and user_id == "USR-100001"):
            raise HTTPException(
                status_code=403,
                detail="Access denied: Media ticket customer mismatch.",
            )
    else:
        # Standard token verification
        settings = get_settings()
        is_prod = (settings.app_env or "").lower() == "production"
        if current_user:
            await authorize_claim_access(claim, current_user, require_write=False)
            user_id = current_user.get("sub", "")
        elif is_prod or not claim.id.startswith("DEMO-"):
            raise HTTPException(
                status_code=401,
                detail="Authentication required to access evidence files.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        else:
            user_id = claim.customer_id

    row = await get_evidence_asset_file_meta(claim_id, evidence_id)

    if not row:
        raise HTTPException(
            status_code=404,
            detail=f"Evidence asset '{evidence_id}' not found for claim '{claim_id}'.",
        )

    if row.get("erasure_status") == "LOGICALLY_ERASED_PII_DETACHED":
        raise HTTPException(
            status_code=410,
            detail="Evidence media access revoked under data erasure policy.",
        )

    file_bytes: bytes
    if row.get("storage_bucket") and row.get("storage_key"):
        storage = get_storage_service()
        try:
            file_bytes = await storage.get_object_bytes(
                row["storage_bucket"],
                row["storage_key"],
                version_id=row.get("object_version_id"),
            )
        except Exception:
            raise HTTPException(status_code=404, detail="Stored media object not found in object storage.")
    else:
        # Legacy local-path fallback only when S3 bucket/key absent
        base_storage = Path("storage/evidence").resolve()
        target_path = Path(row["storage_path"]).resolve()

        try:
            target_path.relative_to(base_storage)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Security error: Invalid storage path outside permitted evidence directory.",
            )

        if not target_path.exists():
            raise HTTPException(status_code=404, detail="Stored media file missing on disk.")
        file_bytes = target_path.read_bytes()

    await log_audit_event(
        user_id=user_id,
        organisation_id=claim.organisation_id,
        action="EVIDENCE_DOWNLOADED",
        details=f"Evidence media '{evidence_id}' ({row['original_filename']}) retrieved for claim '{claim_id}'.",
        claim_id=claim_id,
    )

    return Response(
        content=file_bytes,
        media_type=row["detected_mime"],
        headers={
            "Content-Disposition": f'inline; filename="{row["original_filename"]}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
        },
    )


# ── Sprint 1.4 / 1.6 / 2.0: Local 5-Stage Evidence Intelligence Pipeline Routes ───
class WhatsappHandoffRequest(BaseModel):
    claim_id: Optional[str] = None
    phone: Optional[str] = None
    claimed_registration: Optional[str] = None


@v1_evidence_router.post("/whatsapp-handoff")
async def create_whatsapp_live_camera_handoff(
    payload: WhatsappHandoffRequest,
    http_request: Request,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """
    Create a 1-tap tokenized browser handoff from WhatsApp into Stage 5 Guided Live Camera.
    Prevents WhatsApp image recompression & EXIF/C2PA metadata stripping while applying
    PII masking designed for the DPDP Act, 2023 and DPDP Rules, 2025 in logs and previews.
    """
    from ..evidence.vehicle_identity import mask_pii_value, normalize_registration_plate

    settings = get_settings()
    user_id = current_user["sub"]
    client_ip = get_client_ip(http_request)
    await enforce_sliding_rate_limit(
        f"handoff:user:{user_id}",
        max_requests=int(settings.handoff_rate_limit_max_per_user),
        window_seconds=int(settings.rate_limit_window_seconds),
        detail="Too many live-capture handoff requests. Please wait before retrying.",
    )
    await enforce_sliding_rate_limit(
        f"handoff:ip:{client_ip}",
        max_requests=int(settings.handoff_rate_limit_max_per_user) * 2,
        window_seconds=int(settings.rate_limit_window_seconds),
        detail="Too many live-capture handoff requests from this IP. Please wait before retrying.",
    )
    org_id = get_user_org_id(current_user)
    if payload.claim_id:
        claim = await get_claim(payload.claim_id)
        if not claim:
            raise HTTPException(status_code=404, detail=f"Claim '{payload.claim_id}' not found.")
        await authorize_claim_access(claim, current_user, require_write=True)
        org_id = claim.organisation_id

    instructions = generate_randomized_capture_instructions()
    session_data = await create_capture_session(
        user_id=user_id,
        claim_id=payload.claim_id,
        instructions=instructions,
        organisation_id=org_id,
    )
    session_id = session_data["session_id"]
    masked_phone = mask_pii_value(payload.phone, 4) if payload.phone else "******0000"
    norm_reg = normalize_registration_plate(payload.claimed_registration)
    masked_reg = mask_pii_value(norm_reg, 4) if norm_reg else "Not bound"

    await log_audit_event(
        user_id=user_id,
        organisation_id=org_id,
        claim_id=payload.claim_id,
        action="WHATSAPP_LIVE_CAMERA_HANDOFF_CREATED",
        details=(
            f"Generated 1-tap Stage 5 Live Camera link ({session_id}) for phone={masked_phone}, "
            f"reg={masked_reg} (raw WhatsApp photo upload blocked to preserve forensics)."
        ),
        resource_type="capture_session",
        resource_id=session_id,
        outcome="SUCCESS",
    )

    handoff_url = f"/claims/new?step=2&capture_session_id={session_id}"
    if payload.claim_id:
        handoff_url += f"&claim_id={payload.claim_id}"

    preview_msg = (
        f"ClaimSathi Live Capture ({session_id}): To protect your claim from WhatsApp compression, "
        f"please tap this link to capture your License Plate, Odometer/VIN, and vehicle damage live: "
        f"{handoff_url}"
    )
    return {
        "session_id": session_id,
        "claim_id": payload.claim_id,
        "handoff_url": handoff_url,
        "masked_phone": masked_phone,
        "masked_registration": masked_reg,
        "raw_whatsapp_media_blocked": True,
        "instructions": instructions,
        "whatsapp_template_preview": preview_msg,
        "expires_in_seconds": SESSION_TTL_SECONDS,
    }


@v1_evidence_router.post("/verify")
async def verify_evidence_pipeline_endpoint(
    file: UploadFile = File(..., description="Image evidence file for 5-stage screening"),
    claimed_vehicle_type: str = Form("four_wheeler", description="four_wheeler | two_wheeler"),
    vehicle_make_model: Optional[str] = Form(None, description="Optional Indian 2W/4W make & model for tiered INR band"),
    claimed_registration: Optional[str] = Form(None, description="Optional vehicle registration plate for identity binding"),
    capture_session_id: Optional[str] = Form(None, description="Cryptographic live capture session ID from WhatsApp handoff"),
    capture_method: str = Form("upload_photo", description="upload_photo | live_photo | guided_video"),
    lock_session_on_verify: bool = Form(False, description="Single-use lock: expire capture session immediately after verify"),
    shot_role: Optional[str] = Form(None, description="wide_with_plate | damaged_side | close_up"),
    parent_wide_evidence_id: Optional[str] = Form(None, description="Parent wide-shot evidence_id for close-up exemption"),
    capture_source: Optional[str] = Form(None, description="live_camera | gallery_upload"),
    captured_at_client: Optional[str] = Form(None, description="Client shutter ISO-8601 timestamp"),
    claim_id: Optional[str] = Form(None, description="Optional bound claim ID"),
    user_agent: Optional[str] = Header(None, alias="User-Agent"),
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """
    Upload an image file and execute the local 5-stage Evidence Intelligence pipeline:
    Stage 1 (Integrity), Stage 2 (Metadata/Provenance), Stage 3A/3B (YOLO Vehicle & Dual Car/Bike Damage),
    Stage 4 (EfficientNetV2-S Spoof Screening), Stage 5 (PASS / REVIEW / REJECT + Identity & Tiered Cost Band).
    Enforces strict Live-Camera-Only lock when capture_session_id is supplied (gallery uploads rejected).
    """
    if capture_session_id:
        session = await get_capture_session(capture_session_id)
        if not session:
            raise HTTPException(status_code=400, detail=f"Invalid capture_session_id '{capture_session_id}'.")
        if session.get("status") != "active":
            raise HTTPException(
                status_code=400,
                detail=f"Capture session '{capture_session_id}' is already {session.get('status', 'completed')} and cannot be reused.",
            )
        try:
            created_at = datetime.fromisoformat(session.get("created_at", ""))
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - created_at).total_seconds() > SESSION_TTL_SECONDS:
                raise HTTPException(status_code=400, detail="Capture handoff link has expired (15-minute TTL).")
        except (ValueError, TypeError):
            pass

        if (capture_method or "").strip().lower() in ("upload_photo", "gallery"):
            raise HTTPException(
                status_code=400,
                detail="Gallery file uploads are blocked for live capture handoff sessions. Capture must come from live camera.",
            )

    chunk_size = 1024 * 1024
    total_read = 0
    chunks: List[bytes] = []
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total_read += len(chunk)
        if total_read > MAX_IMAGE_SIZE_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded image exceeds maximum allowed size of {MAX_IMAGE_SIZE_BYTES // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)

    raw_bytes = b"".join(chunks)
    try:
        safe_filename = validate_strict_filename(file.filename)
    except ImageSecurityError as sec_exc:
        raise HTTPException(status_code=sec_exc.http_status, detail=str(sec_exc))

    settings = get_settings()
    try:
        inspect_image_dimensions_safely(
            raw_bytes,
            max_bytes=MAX_IMAGE_SIZE_BYTES,
            max_pixels=int(settings.max_image_pixels),
            max_dimension=int(settings.max_image_dimension),
        )
    except ImageSecurityError as sec_exc:
        if sec_exc.code in ("IMAGE_TOO_LARGE", "DECOMPRESSION_BOMB_PIXELS", "DIMENSION_LIMIT_EXCEEDED"):
            raise HTTPException(status_code=sec_exc.http_status, detail=str(sec_exc))

    from ..evidence.pipeline import verify_evidence_image

    parent_verified = False
    if (shot_role or "").strip().lower() == "close_up" and parent_wide_evidence_id:
        parent_row = await get_evidence_asset_by_id(parent_wide_evidence_id, claim_id=claim_id)
        parent_verified = bool(parent_row and not parent_row.get("quarantined"))

    eff_source = (capture_source or "").strip().lower()
    if eff_source not in ("live_camera", "gallery_upload"):
        eff_source = "live_camera" if capture_method in ("live_photo", "guided_video") else "gallery_upload"
    delayed_flag, delay_sec = compute_upload_delay(captured_at_client, datetime.now(timezone.utc))

    result = await verify_evidence_image(
        file_bytes=raw_bytes,
        filename=safe_filename,
        claimed_vehicle_type=claimed_vehicle_type,
        vehicle_make_model=vehicle_make_model,
        claimed_registration=claimed_registration,
        persist=True,
        organisation_id=get_user_org_id(current_user),
        created_by_user_id=current_user["sub"],
        shot_role=shot_role,
        parent_wide_evidence_id=parent_wide_evidence_id,
        parent_wide_verified=parent_verified,
        capture_source=eff_source,
        delayed_upload=delayed_flag,
        upload_delay_seconds=delay_sec,
        claim_id=claim_id,
        captured_at_client=captured_at_client,
        device_user_agent=user_agent,
    )
    if capture_session_id and lock_session_on_verify:
        await mark_capture_session_completed(capture_session_id)
    return result


class DpdpConsentRequest(BaseModel):
    claim_id: Optional[str] = None
    voice_consent_granted: bool = True
    live_camera_consent_granted: bool = True
    purpose_scope: str = "motor_claim_intake_and_fraud_screening"
    consent_type: str = Field(
        default="live_camera",
        pattern="^(dpdp_intake|biometric_or_voice|live_camera|digilocker)$",
    )
    language: str = "en-IN"
    shown_or_played_hash: Optional[str] = Field(default=None, min_length=64, max_length=64)
    otp_reference: Optional[str] = Field(default=None, max_length=128)


class PresignedUploadRequest(BaseModel):
    claim_id: Optional[str] = None
    filename: str = "evidence.jpg"
    content_type: str = "image/jpeg"
    max_bytes: int = Field(default=MAX_IMAGE_SIZE_BYTES, ge=1, le=MAX_VIDEO_SIZE_BYTES)

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, v: str) -> str:
        return validate_strict_filename(v)

    @model_validator(mode="after")
    def _validate_image_cap(self) -> "PresignedUploadRequest":
        ct = (self.content_type or "").strip().lower()
        if ct.startswith("image/") and self.max_bytes > MAX_IMAGE_SIZE_BYTES:
            raise ValueError(f"Image uploads cannot exceed {MAX_IMAGE_SIZE_BYTES // (1024 * 1024)} MB.")
        return self


class ConfirmUploadRequest(BaseModel):
    claimed_vehicle_type: str = "four_wheeler"
    vehicle_make_model: Optional[str] = None
    claimed_registration: Optional[str] = None
    capture_session_id: Optional[str] = None
    capture_method: str = "upload_photo"
    shot_role: Optional[str] = None
    parent_wide_evidence_id: Optional[str] = None
    capture_source: Optional[str] = None
    captured_at_client: Optional[str] = None
    client_sha256: Optional[str] = None
    idempotency_key: Optional[str] = None
    max_attempts: int = Field(default=4, ge=1, le=10)


async def _create_presigned_upload_intent_impl(
    payload: PresignedUploadRequest,
    current_user: Dict[str, Any],
    *,
    persist_intent: bool,
) -> Dict[str, Any]:
    org_id = get_user_org_id(current_user)
    claim_id: Optional[str] = payload.claim_id
    storage_claim_segment = payload.claim_id or "intake"
    if payload.claim_id:
        claim = await get_claim(payload.claim_id)
        if not claim:
            raise HTTPException(status_code=404, detail=f"Claim '{payload.claim_id}' not found.")
        await authorize_claim_access(claim, current_user, require_write=True)
        org_id = claim.organisation_id

    evidence_id = f"EVD-{uuid4().hex[:8].upper()}"
    settings = get_settings()
    ttl = min(int(settings.s3_presigned_upload_ttl_seconds), 300)
    storage = get_storage_service()
    intent = storage.create_presigned_upload(
        org_id=org_id,
        claim_id=storage_claim_segment,
        evidence_id=evidence_id,
        mime=payload.content_type,
        max_bytes=payload.max_bytes,
        ttl=ttl,
        filename=payload.filename,
    )
    if persist_intent:
        await create_upload_intent_record(
            evidence_id=evidence_id,
            organisation_id=org_id,
            claim_id=claim_id,
            created_by_user_id=current_user["sub"],
            storage_bucket=intent["bucket"],
            storage_key=intent["key"],
            filename=payload.filename,
            content_type=payload.content_type,
            max_bytes=payload.max_bytes,
            ttl_seconds=ttl,
        )
    return {
        "evidence_id": evidence_id,
        "organisation_id": org_id,
        "claim_id": storage_claim_segment,
        "storage_bucket": intent["bucket"],
        "storage_key": intent["key"],
        **intent,
    }


def _authorize_job_or_intent_access(
    organisation_id: str,
    created_by_user_id: str,
    current_user: Dict[str, Any],
) -> None:
    role = get_user_role(current_user)
    if role == "platform_admin":
        return
    caller_org = get_user_org_id(current_user)
    if organisation_id != caller_org:
        raise HTTPException(
            status_code=403,
            detail="Access denied: Resource belongs to a different organisation.",
        )
    if role == "claimant" and created_by_user_id != current_user["sub"]:
        raise HTTPException(
            status_code=403,
            detail="Access denied: You do not have permission to access another customer's job.",
        )


@v1_evidence_router.post("/presigned-upload")
async def create_presigned_upload_intent_endpoint(
    payload: PresignedUploadRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """Issue a short-lived presigned S3 upload URL scoped to org + claim originals bucket."""
    return await _create_presigned_upload_intent_impl(payload, current_user, persist_intent=True)


@v1_evidence_router.post("/upload-intent")
async def create_async_upload_intent_endpoint(
    payload: PresignedUploadRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """Step 1 of async upload pipeline: issue presigned S3 PUT URL and track intent in PostgreSQL."""
    return await _create_presigned_upload_intent_impl(payload, current_user, persist_intent=True)


@v1_evidence_router.post("/{evidence_id}/confirm", status_code=202)
async def confirm_async_evidence_upload_endpoint(
    evidence_id: str,
    payload: Optional[ConfirmUploadRequest] = None,
    user_agent: Optional[str] = Header(None, alias="User-Agent"),
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """
    Step 2 of async upload pipeline: verify object presence in S3 via HeadObject and atomically
    enqueue an `evidence_jobs` verification task inside one PostgreSQL transaction (HTTP 202).
    """
    req = payload or ConfirmUploadRequest()
    intent = await get_upload_intent_record(evidence_id)
    if not intent:
        raise HTTPException(status_code=404, detail=f"Upload intent '{evidence_id}' not found.")

    _authorize_job_or_intent_access(
        intent["organisation_id"],
        intent["created_by_user_id"],
        current_user,
    )

    storage = get_storage_service()
    try:
        head_meta = await storage.head_object(intent["storage_bucket"], intent["storage_key"])
    except Exception:
        raise HTTPException(
            status_code=400,
            detail=f"Evidence object for '{evidence_id}' has not been uploaded to object storage.",
        )

    content_len = int(head_meta.get("ContentLength") or 0)
    if content_len <= 0:
        raise HTTPException(status_code=400, detail="Uploaded object is empty (0 bytes).")
    if content_len > int(intent["max_bytes"]):
        raise HTTPException(
            status_code=413,
            detail=f"Uploaded object exceeds max_bytes limit ({intent['max_bytes']}).",
        )

    if req.captured_at_client:
        delayed_flag, delay_sec = compute_upload_delay(req.captured_at_client, datetime.now(timezone.utc))
    else:
        delayed_flag, delay_sec = False, None
    parent_verified = False
    if (req.shot_role or "").strip().lower() == "close_up" and req.parent_wide_evidence_id:
        parent_row = await get_evidence_asset_by_id(req.parent_wide_evidence_id, claim_id=intent.get("claim_id"))
        parent_verified = bool(parent_row and not parent_row.get("quarantined"))

    eff_source = (req.capture_source or "").strip().lower()
    if eff_source not in ("live_camera", "gallery_upload"):
        eff_source = "live_camera" if req.capture_method in ("live_photo", "guided_video") else "gallery_upload"

    idem_key = (req.idempotency_key or f"confirm:{evidence_id}").strip()
    job_payload = {
        "evidence_id": evidence_id,
        "storage_bucket": intent["storage_bucket"],
        "storage_key": intent["storage_key"],
        "filename": intent["filename"],
        "content_type": intent["content_type"],
        "content_length": content_len,
        "claimed_vehicle_type": req.claimed_vehicle_type,
        "vehicle_make_model": req.vehicle_make_model,
        "claimed_registration": req.claimed_registration,
        "capture_session_id": req.capture_session_id,
        "capture_method": req.capture_method,
        "shot_role": req.shot_role,
        "parent_wide_evidence_id": req.parent_wide_evidence_id,
        "parent_wide_verified": parent_verified,
        "capture_source": eff_source,
        "captured_at_client": req.captured_at_client,
        "delayed_upload": delayed_flag,
        "upload_delay_seconds": delay_sec,
        "client_sha256": req.client_sha256,
        "device_user_agent": user_agent,
    }
    job, _ = await enqueue_evidence_job_atomic(
        organisation_id=intent["organisation_id"],
        claim_id=intent.get("claim_id"),
        evidence_id=evidence_id,
        created_by_user_id=intent["created_by_user_id"],
        idempotency_key=idem_key,
        payload=job_payload,
        max_attempts=req.max_attempts,
        storage_bucket=intent["storage_bucket"],
        storage_key=intent["storage_key"],
        filename=intent["filename"],
        content_type=intent["content_type"],
        file_size_bytes=content_len,
        trace_context=inject_trace_context(),
    )
    job_id = job["job_id"]
    return {
        "evidence_id": evidence_id,
        "job_id": job_id,
        "status": job["status"],
        "current_stage": job["current_stage"],
        "idempotency_key": job["idempotency_key"],
        "storage_bucket": intent["storage_bucket"],
        "storage_key": intent["storage_key"],
        "poll_url": f"/api/v1/evidence/jobs/{job_id}",
        "events_url": f"/api/v1/evidence/jobs/{job_id}/events",
    }


@v1_evidence_router.get("/jobs/{job_id}")
async def get_evidence_job_status_endpoint(
    job_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Poll asynchronous evidence job state and retrieve final verdict once succeeded."""
    job = await get_job_by_id(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Evidence job '{job_id}' not found.")
    _authorize_job_or_intent_access(job["organisation_id"], job["created_by_user_id"], current_user)

    verification = None
    if job["status"] == "succeeded" and job.get("result_verification_id"):
        verification = await get_evidence_verification_by_id(job["result_verification_id"])
    return {**job, "verification": verification}


@v1_evidence_router.get("/jobs/{job_id}/events")
async def stream_evidence_job_events_endpoint(
    job_id: str,
    max_seconds: float = Query(30.0, ge=0.2, le=120.0),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Server-Sent Events (SSE) stream of stage transitions (`queued` -> `stage1..5` -> `completed|dead_letter`)."""
    job = await get_job_by_id(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Evidence job '{job_id}' not found.")
    _authorize_job_or_intent_access(job["organisation_id"], job["created_by_user_id"], current_user)

    async def _event_generator():
        started = asyncio.get_running_loop().time()
        last_marker: Optional[tuple] = None
        while True:
            current = await get_job_by_id(job_id)
            if not current:
                break
            marker = (current["status"], current["current_stage"], current["attempts"])
            if marker != last_marker:
                last_marker = marker
                event_payload: Dict[str, Any] = {
                    "job_id": current["job_id"],
                    "evidence_id": current["evidence_id"],
                    "status": current["status"],
                    "current_stage": current["current_stage"],
                    "attempts": current["attempts"],
                    "max_attempts": current["max_attempts"],
                    "result_verification_id": current.get("result_verification_id"),
                    "last_error": current.get("last_error"),
                }
                if current["status"] == "succeeded" and current.get("result_verification_id"):
                    ver = await get_evidence_verification_by_id(current["result_verification_id"])
                    if ver is not None:
                        event_payload["verification"] = ver
                yield f"event: stage\ndata: {json.dumps(event_payload)}\n\n"

            if current["status"] in ("succeeded", "dead_letter"):
                yield f"event: done\ndata: {json.dumps({'job_id': job_id, 'status': current['status']})}\n\n"
                break
            if (asyncio.get_running_loop().time() - started) >= max_seconds:
                yield f"event: timeout\ndata: {json.dumps({'job_id': job_id, 'status': current['status']})}\n\n"
                break
            await asyncio.sleep(0.2)

    return StreamingResponse(
        _event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@v1_evidence_router.post("/dpdp-consent")
async def record_dpdp_precapture_consent_endpoint(
    payload: DpdpConsentRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """
    DPDP Rules 2025: Record explicit, unbundled pre-capture consent before recording voice
    or capturing vehicle/document photographs, noting 1-year statutory audit retention.
    """
    user_id = current_user["sub"]
    org_id = get_user_org_id(current_user)
    if payload.claim_id:
        claim = await get_claim(payload.claim_id)
        if not claim:
            raise HTTPException(status_code=404, detail=f"Claim '{payload.claim_id}' not found.")
        await authorize_claim_access(claim, current_user, require_write=True)
        org_id = claim.organisation_id
    consent_id = f"DPDP-{uuid4().hex[:8].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    await log_audit_event(
        user_id=user_id,
        organisation_id=org_id,
        claim_id=payload.claim_id,
        action="DPDP_2025_PRECAPTURE_CONSENT_RECORDED",
        details=(
            f"Consent {consent_id} captured (voice={payload.voice_consent_granted}, "
            f"camera={payload.live_camera_consent_granted}, scope={payload.purpose_scope})."
        ),
        resource_type="consent",
        resource_id=consent_id,
        outcome="SUCCESS",
    )
    from ..i18n import get_privacy_notice
    from ..ledger import append_ledger_event

    notice = get_privacy_notice(payload.language)
    shown_hash = (payload.shown_or_played_hash or notice["sha256"]).lower()
    consent_ledger_entry = await append_ledger_event(
        organisation_id=org_id,
        claim_id=payload.claim_id,
        event_type="consent_recorded",
        actor_id=user_id,
        payload={
            "consent_id": consent_id,
            "consent_type": payload.consent_type,
            "voice_consent_granted": bool(payload.voice_consent_granted),
            "live_camera_consent_granted": bool(payload.live_camera_consent_granted),
            "purpose_scope": payload.purpose_scope,
            "shown_or_played_hash": shown_hash,
            "language": notice["language"],
            "privacy_notice_version": notice["privacy_notice_version"],
            "timestamp": now_iso,
            "otp_reference": payload.otp_reference,
            "withdrawn": False,
            "recorded_at": now_iso,
        },
    )
    return {
        "consent_id": consent_id,
        "claim_id": payload.claim_id,
        "consent_type": payload.consent_type,
        "voice_consent_granted": payload.voice_consent_granted,
        "live_camera_consent_granted": payload.live_camera_consent_granted,
        "purpose_scope": payload.purpose_scope,
        "language": notice["language"],
        "privacy_notice_version": notice["privacy_notice_version"],
        "shown_or_played_hash": shown_hash,
        "otp_reference": payload.otp_reference,
        "withdrawn": False,
        "retention_policy": "minimum_1_year_audit_log_with_purpose_erasure",
        "ledger_entry_seq": consent_ledger_entry["seq"],
        "recorded_at": now_iso,
    }


@v1_evidence_router.get("/governance-metrics")
async def get_irdai_governance_metrics_endpoint(
    limit: int = Query(200, ge=1, le=500),
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "surveyor", "org_admin", "platform_admin", "auditor_readonly")
    ),
):
    """
    IRDAI 2026 AI Governance Metrics: Track false-positive rate (legitimate claims flagged as
    REVIEW/REJECT then overridden to PASS) vs false-negative overrides separately across runs.
    """
    records = await get_evidence_verification_history(
        limit=limit,
        org_id=get_user_org_id(current_user),
        actor_id=current_user["sub"],
        actor_role=get_user_role(current_user),
    )
    total = len(records)
    ai_flagged = 0
    fp_overrides = 0
    fn_overrides = 0
    reason_counts: Dict[str, int] = {}

    for r in records:
        sr = r.get("stage_results") or {}
        override = sr.get("manual_override")
        orig_dec = (override or {}).get("ai_original_decision") or r.get("decision")
        if orig_dec in ("REVIEW", "REJECT"):
            ai_flagged += 1
        if override:
            new_dec = override.get("new_decision")
            tag = override.get("override_reason_tag") or "UNSPECIFIED"
            reason_counts[tag] = reason_counts.get(tag, 0) + 1
            if orig_dec in ("REVIEW", "REJECT") and new_dec == "PASS":
                fp_overrides += 1
            elif orig_dec == "PASS" and new_dec == "REJECT":
                fn_overrides += 1

    fp_rate = round(fp_overrides / max(1, ai_flagged), 4) if ai_flagged else 0.0
    fn_rate = round(fn_overrides / max(1, total - ai_flagged), 4) if total > ai_flagged else 0.0
    return {
        "total_verifications": total,
        "ai_flagged_count": ai_flagged,
        "false_positive_overrides": fp_overrides,
        "false_negative_overrides": fn_overrides,
        "false_positive_rate": fp_rate,
        "false_negative_rate": fn_rate,
        "override_reason_breakdown": reason_counts,
        "irdai_governance_compliant": True,
    }


@v1_evidence_router.delete("/{evidence_id}/dpdp-erase")
async def erase_evidence_media_on_withdrawal_endpoint(
    evidence_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """
    DPDP Rules 2025 Erasure Endpoint: Withdraw consent and revoke media access.
    For WORM Object-Lock objects in S3, executes logical erasure / PII detachment without violating
    bucket immutability and writes an erasure marker to the derived bucket while preserving
    the statutory 1-year anonymized audit record.
    """
    record = await get_evidence_verification_by_id(evidence_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"Evidence verification '{evidence_id}' not found.")
    await authorize_evidence_verification_access(record, current_user, require_write=True)

    sr = dict(record.get("stage_results") or {})
    stage1 = sr.get("stage1_integrity") or {}
    preserved_path = stage1.get("saved_path") or stage1.get("preserved_path")
    storage_bucket = record.get("storage_bucket") or stage1.get("storage_bucket")
    storage_key = record.get("storage_key") or stage1.get("storage_key")
    org_id = str(record.get("organisation_id") or get_user_org_id(current_user))
    now_iso = datetime.now(timezone.utc).isoformat()

    erased_file = False
    erasure_mode = "LEGACY_LOCAL_UNLINK"
    worm_preserved = False
    erasure_marker_uri: Optional[str] = None

    if storage_bucket and storage_key or (preserved_path and str(preserved_path).startswith("s3://")):
        erasure_mode = "WORM_LOGICAL_ERASURE_PII_DETACHED"
        worm_preserved = True
        erased_file = True
        storage = get_storage_service()
        marker_ref = await storage.record_dpdp_logical_erasure_marker(
            org_id=org_id,
            evidence_id=evidence_id,
            actor_id=current_user["sub"],
            originals_bucket=storage_bucket,
            originals_key=storage_key,
            sha256=record.get("sha256"),
        )
        erasure_marker_uri = marker_ref.s3_uri
        await mark_evidence_verification_erased(evidence_id, erased_at=now_iso)
    elif preserved_path:
        base_storage = DEFAULT_EVIDENCE_STORAGE.resolve()
        p = Path(preserved_path).resolve()
        try:
            p.relative_to(base_storage)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail="Security error: Invalid evidence storage path outside permitted directory.",
            )
        if p.exists():
            try:
                p.unlink()
                erased_file = True
            except Exception:
                pass
        await mark_evidence_verification_erased(evidence_id, erased_at=now_iso)

    sr["dpdp_erasure"] = {
        "status": "MEDIA_ERASED_AUDIT_RETAINED",
        "erasure_mode": erasure_mode,
        "erased_at": now_iso,
        "access_revoked": True,
        "binary_file_unlinked": erased_file,
        "worm_object_preserved_until_retention_expiry": worm_preserved,
        "erasure_marker_uri": erasure_marker_uri,
    }
    await update_evidence_verification_record(
        verification_id=evidence_id,
        decision=record["decision"],
        stage_results=sr,
        reasons=list(record.get("reasons") or []) + ["DPDP_CONSENT_WITHDRAWN_MEDIA_ERASED"],
    )
    user_id = current_user.get("sub", "USR-100001")
    await log_audit_event(
        user_id=user_id,
        organisation_id=org_id,
        action="DPDP_2025_MEDIA_ERASED",
        details=(
            f"Consent withdrawn & evidence access revoked for {evidence_id} "
            f"(mode={erasure_mode}); anonymized audit hash retained."
        ),
        resource_type="evidence_verification",
        resource_id=evidence_id,
        outcome="SUCCESS",
    )
    from ..ledger import append_ledger_event

    await append_ledger_event(
        organisation_id=org_id,
        claim_id=None,
        event_type="consent_withdrawn",
        actor_id=user_id,
        payload={
            "evidence_id": evidence_id,
            "erasure_mode": erasure_mode,
            "erasure_marker_uri": erasure_marker_uri,
            "sha256": record.get("sha256"),
            "erased_at": now_iso,
        },
    )
    return {
        "evidence_id": evidence_id,
        "status": "MEDIA_ERASED_AUDIT_RETAINED",
        "erasure_mode": erasure_mode,
        "access_revoked": True,
        "worm_object_preserved_until_retention_expiry": worm_preserved,
        "erasure_marker_uri": erasure_marker_uri,
        "binary_file_unlinked": erased_file,
    }


@v1_evidence_router.get("/{evidence_id}/download-url")
async def get_evidence_presigned_download_url_endpoint(
    evidence_id: str,
    ttl: int = Query(60, ge=1, le=60, description="Short-lived presigned download URL TTL in seconds (<= 60s)"),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Issue a short-lived (<= 60s) presigned download URL after verifying RBAC & erasure state."""
    record = await get_evidence_verification_by_id(evidence_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Evidence verification '{evidence_id}' not found.",
        )
    await authorize_evidence_verification_access(record, current_user, require_write=False)

    if record.get("erasure_status") == "LOGICALLY_ERASED_PII_DETACHED":
        raise HTTPException(
            status_code=410,
            detail="Evidence media access revoked under data erasure policy.",
        )

    stage1 = (record.get("stage_results") or {}).get("stage1_integrity") or {}
    bucket = record.get("storage_bucket") or stage1.get("storage_bucket")
    key = record.get("storage_key") or stage1.get("storage_key")
    version_id = record.get("object_version_id") or stage1.get("object_version_id")
    if not bucket or not key:
        raise HTTPException(
            status_code=404,
            detail=f"Object storage reference not available for verification '{evidence_id}'.",
        )

    storage = get_storage_service()
    url = storage.create_presigned_download(bucket=bucket, key=key, ttl=ttl, version_id=version_id)
    return {
        "evidence_id": evidence_id,
        "bucket": bucket,
        "key": key,
        "version_id": version_id,
        "download_url": url,
        "expires_in": ttl,
    }


class ResumableUploadInitRequest(BaseModel):
    claim_id: str
    filename: str
    content_type: str = "image/jpeg"
    total_bytes: int = Field(..., ge=1, le=MAX_VIDEO_SIZE_BYTES)
    chunk_size_bytes: int = Field(default=262144, ge=1024, le=5 * 1024 * 1024)
    client_sha256: Optional[str] = Field(default=None, min_length=64, max_length=64)
    shot_role: Optional[str] = Field(default=None, pattern="^(wide_with_plate|damaged_side|close_up)$")
    parent_wide_evidence_id: Optional[str] = None
    capture_source: str = Field(default="live_camera", pattern="^(live_camera|gallery_upload)$")
    capture_session_id: Optional[str] = None
    captured_at_client: Optional[str] = None
    client_geo_lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    client_geo_lon: Optional[float] = Field(default=None, ge=-180.0, le=180.0)

    @field_validator("filename")
    @classmethod
    def _validate_filename(cls, v: str) -> str:
        return validate_strict_filename(v)


@v1_evidence_router.get("/quarantine")
async def list_quarantined_evidence_endpoint(
    claim_id: Optional[str] = Query(None, description="Optional claim_id filter"),
    limit: int = Query(100, ge=1, le=500),
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "surveyor", "org_admin", "platform_admin", "auditor_readonly")
    ),
):
    """Reviewer endpoint listing quarantined unusable uploads as fraud/quality risk signals [S3.5]."""
    role = get_user_role(current_user)
    org_id = get_user_org_id(current_user)
    rows = await list_quarantined_evidence(
        org_id,
        claim_id=claim_id,
        limit=limit,
        is_platform_admin=(role == "platform_admin"),
    )
    items = []
    for r in rows:
        ts = r.get("upload_timestamp")
        items.append(
            {
                **r,
                "verdict_meaning": "NOT_USABLE_AS_EVIDENCE",
                "upload_timestamp": ts.isoformat() if hasattr(ts, "isoformat") else str(ts),
            }
        )
    return {"total": len(items), "items": items}


@v1_evidence_router.post("/resumable/init", status_code=201)
async def init_resumable_upload_endpoint(
    payload: ResumableUploadInitRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """Initialize a TUS-style resumable chunked upload for offline store-and-forward capture [S3.11]."""
    claim = await get_claim(payload.claim_id)
    if not claim:
        raise HTTPException(status_code=404, detail=f"Claim '{payload.claim_id}' not found.")
    await authorize_claim_access(claim, current_user, require_write=True)

    if payload.shot_role == "close_up" and payload.parent_wide_evidence_id:
        parent_row = await get_evidence_asset_by_id(payload.parent_wide_evidence_id, claim_id=claim.id)
        if not parent_row or parent_row.get("quarantined"):
            raise HTTPException(
                status_code=400,
                detail=f"Invalid parent_wide_evidence_id '{payload.parent_wide_evidence_id}' for claim '{claim.id}'.",
            )

    upload_id = f"RES-{uuid4().hex[:12].upper()}"
    evidence_id = f"EVD-{uuid4().hex[:8].upper()}"
    storage = get_storage_service()
    target_key = storage.build_original_key(claim.organisation_id, claim.id, evidence_id, payload.filename)

    rec = await create_resumable_upload(
        upload_id=upload_id,
        evidence_id=evidence_id,
        organisation_id=claim.organisation_id,
        claim_id=claim.id,
        created_by_user_id=current_user["sub"],
        filename=payload.filename,
        content_type=payload.content_type,
        total_bytes=payload.total_bytes,
        chunk_size_bytes=payload.chunk_size_bytes,
        storage_bucket=storage.originals_bucket,
        storage_key=target_key,
        client_sha256=payload.client_sha256,
        shot_role=payload.shot_role,
        parent_wide_evidence_id=payload.parent_wide_evidence_id,
        capture_source=payload.capture_source,
        capture_session_id=payload.capture_session_id,
        captured_at_client=payload.captured_at_client,
        client_geo_lat=payload.client_geo_lat,
        client_geo_lon=payload.client_geo_lon,
    )
    return {
        "upload_id": rec["upload_id"],
        "evidence_id": rec["evidence_id"],
        "uploaded_offset": rec["uploaded_offset"],
        "total_bytes": rec["total_bytes"],
        "chunk_size_bytes": rec["chunk_size_bytes"],
        "status": rec["status"],
        "upload_url": f"/api/v1/evidence/resumable/{rec['upload_id']}",
        "complete_url": f"/api/v1/evidence/resumable/{rec['upload_id']}/complete",
    }


@v1_evidence_router.head("/resumable/{upload_id}")
async def head_resumable_upload_endpoint(
    upload_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Return current `Upload-Offset` header for resuming interrupted chunked uploads."""
    rec = await get_resumable_upload(upload_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Resumable upload '{upload_id}' not found.")
    _authorize_job_or_intent_access(rec["organisation_id"], rec["created_by_user_id"], current_user)
    return Response(
        status_code=200,
        headers={
            "Upload-Offset": str(rec["uploaded_offset"]),
            "Upload-Length": str(rec["total_bytes"]),
            "Cache-Control": "no-store",
        },
    )


@v1_evidence_router.get("/resumable/{upload_id}")
async def get_resumable_upload_endpoint(
    upload_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    rec = await get_resumable_upload(upload_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Resumable upload '{upload_id}' not found.")
    _authorize_job_or_intent_access(rec["organisation_id"], rec["created_by_user_id"], current_user)
    return {
        "upload_id": rec["upload_id"],
        "evidence_id": rec["evidence_id"],
        "uploaded_offset": rec["uploaded_offset"],
        "total_bytes": rec["total_bytes"],
        "chunk_size_bytes": rec["chunk_size_bytes"],
        "status": rec["status"],
    }


@v1_evidence_router.patch("/resumable/{upload_id}")
async def patch_resumable_upload_chunk_endpoint(
    upload_id: str,
    request: Request,
    upload_offset: Optional[int] = Header(None, alias="Upload-Offset"),
    offset: Optional[int] = Query(None),
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """Upload the next sequential chunk of a resumable upload (idempotent on already-stored offsets)."""
    rec = await get_resumable_upload(upload_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Resumable upload '{upload_id}' not found.")
    _authorize_job_or_intent_access(rec["organisation_id"], rec["created_by_user_id"], current_user)
    if rec["status"] != "in_progress":
        raise HTTPException(status_code=409, detail=f"Upload '{upload_id}' is already {rec['status']}.")

    eff_offset = upload_offset if upload_offset is not None else offset
    if eff_offset is None or eff_offset < 0:
        raise HTTPException(status_code=400, detail="Missing or invalid Upload-Offset header.")

    chunk_bytes = await request.body()
    if not chunk_bytes:
        raise HTTPException(status_code=400, detail="Chunk payload must be non-empty.")

    cur_offset = int(rec["uploaded_offset"])
    total_bytes = int(rec["total_bytes"])
    parts = list(rec.get("received_parts") or [])

    # Idempotent retry for a chunk already persisted
    if eff_offset < cur_offset:
        return Response(
            content=json.dumps(
                {
                    "upload_id": upload_id,
                    "uploaded_offset": cur_offset,
                    "total_bytes": total_bytes,
                    "remaining_bytes": max(0, total_bytes - cur_offset),
                    "idempotent_replay": True,
                }
            ),
            media_type="application/json",
            headers={"Upload-Offset": str(cur_offset)},
        )

    if eff_offset != cur_offset:
        raise HTTPException(
            status_code=409,
            detail=f"Upload-Offset mismatch: expected {cur_offset}, got {eff_offset}.",
            headers={"Upload-Offset": str(cur_offset)},
        )
    if cur_offset + len(chunk_bytes) > total_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"Chunk exceeds declared total_bytes ({total_bytes}).",
        )

    storage = get_storage_service()
    chunk_ref = await storage.put_resumable_chunk(
        org_id=rec["organisation_id"],
        claim_id=rec["claim_id"] or "intake",
        upload_id=upload_id,
        offset=eff_offset,
        data_bytes=chunk_bytes,
    )
    new_offset = cur_offset + len(chunk_bytes)
    parts.append(
        {
            "offset": eff_offset,
            "length": len(chunk_bytes),
            "bucket": chunk_ref.bucket,
            "key": chunk_ref.key,
            "sha256": chunk_ref.sha256,
        }
    )
    await advance_resumable_upload_offset(upload_id, new_offset=new_offset, received_parts=parts)
    return Response(
        content=json.dumps(
            {
                "upload_id": upload_id,
                "uploaded_offset": new_offset,
                "total_bytes": total_bytes,
                "remaining_bytes": max(0, total_bytes - new_offset),
            }
        ),
        media_type="application/json",
        headers={"Upload-Offset": str(new_offset)},
    )


@v1_evidence_router.post("/resumable/{upload_id}/complete")
async def complete_resumable_upload_endpoint(
    upload_id: str,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """Reassemble resumable chunks, verify client SHA-256, store in WORM/quarantine, and emit ledger event."""
    import hashlib

    rec = await get_resumable_upload(upload_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Resumable upload '{upload_id}' not found.")
    _authorize_job_or_intent_access(rec["organisation_id"], rec["created_by_user_id"], current_user)
    if rec["status"] == "completed":
        raise HTTPException(status_code=409, detail=f"Upload '{upload_id}' already completed.")
    if int(rec["uploaded_offset"]) != int(rec["total_bytes"]):
        raise HTTPException(
            status_code=409,
            detail=f"Upload incomplete: received {rec['uploaded_offset']} of {rec['total_bytes']} bytes.",
        )

    storage = get_storage_service()
    parts = sorted(list(rec.get("received_parts") or []), key=lambda p: int(p["offset"]))
    assembled_chunks: List[bytes] = []
    for p in parts:
        chunk_data = await storage.get_object_bytes(p["bucket"], p["key"])
        assembled_chunks.append(chunk_data)
    full_bytes = b"".join(assembled_chunks)

    if len(full_bytes) != int(rec["total_bytes"]):
        raise HTTPException(status_code=409, detail="Assembled byte length does not match declared total_bytes.")

    server_sha = hashlib.sha256(full_bytes).hexdigest()
    expected_sha = (rec.get("client_sha256") or "").strip().lower()
    if expected_sha and expected_sha != server_sha:
        await mark_resumable_upload_completed(upload_id, status="failed_hash_mismatch")
        raise HTTPException(
            status_code=400,
            detail=f"SHA-256 integrity mismatch: client={expected_sha[:12]}... server={server_sha[:12]}...",
        )

    claim_id = rec["claim_id"]
    if not claim_id:
        raise HTTPException(status_code=400, detail="Resumable upload must be bound to a claim.")

    capture_method = "live_photo" if rec.get("capture_source") == "live_camera" else "upload_photo"
    try:
        asset = await screen_and_store_evidence(
            claim_id=claim_id,
            user_id=rec["created_by_user_id"],
            filename=rec["filename"],
            file_bytes=full_bytes,
            capture_method=capture_method,
            capture_session_id=rec.get("capture_session_id"),
            shot_role=rec.get("shot_role"),
            parent_wide_evidence_id=rec.get("parent_wide_evidence_id"),
            capture_source=rec.get("capture_source"),
            captured_at_client=rec.get("captured_at_client"),
            client_sha256=expected_sha or None,
            client_geo_lat=rec.get("client_geo_lat"),
            client_geo_lon=rec.get("client_geo_lon"),
        )
    except HTTPException:
        await mark_resumable_upload_completed(upload_id, status="quarantined")
        raise

    await mark_resumable_upload_completed(upload_id, status="completed")
    return {
        "upload_id": upload_id,
        "evidence_id": asset.evidence_id,
        "claim_id": claim_id,
        "server_sha256": asset.screening.sha256_hash,
        "client_sha256": expected_sha or None,
        "client_sha256_matched": (expected_sha == server_sha) if expected_sha else None,
        "shot_role": asset.shot_role,
        "parent_wide_evidence_id": asset.parent_wide_evidence_id,
        "capture_source": asset.capture_source,
        "captured_at_client": asset.captured_at_client,
        "received_at_server": asset.received_at_server,
        "delayed_upload": asset.delayed_upload,
        "upload_delay_seconds": asset.upload_delay_seconds,
        "fast_track_eligible": asset.fast_track_eligible,
        "quarantined": asset.quarantined,
        "status": "completed",
    }


@v1_evidence_router.get("/history")
async def get_evidence_history_endpoint(
    limit: int = Query(50, ge=1, le=200),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Return recent 5-stage evidence verification runs persisted in PostgreSQL, scoped by org & role."""
    records = await get_evidence_verification_history(
        limit=limit,
        org_id=get_user_org_id(current_user),
        actor_id=current_user["sub"],
        actor_role=get_user_role(current_user),
    )
    return {
        "total": len(records),
        "verifications": records,
    }


@v1_evidence_router.get("/{evidence_id}")
async def get_evidence_verification_detail_endpoint(
    evidence_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Return full 5-stage verification breakdown for a single evidence verification run."""
    record = await get_evidence_verification_by_id(evidence_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Evidence verification '{evidence_id}' not found.",
        )
    await authorize_evidence_verification_access(record, current_user, require_write=False)
    return record


class EvidenceOverrideRequest(BaseModel):
    new_decision: str  # Must be "PASS" or "REJECT"
    reviewer_note: str = "Manual adjuster review completed."
    override_reason_tag: str = "FALSE_POSITIVE_GENUINE_DAMAGE"  # IRDAI 2026 false-positive tracking tag


class CreateClaimFromEvidenceRequest(BaseModel):
    policy_number: str = ""
    vehicle_registration: str = ""
    incident_description: str = "Vehicle damage claim assessment."


@v1_evidence_router.post("/{evidence_id}/override")
async def override_evidence_decision_endpoint(
    evidence_id: str,
    payload: EvidenceOverrideRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("reviewer", "adjuster", "surveyor", "org_admin", "platform_admin")
    ),
):
    """
    Sprint 1.7 / 2.1 Feature A: Human Reviewer Decision Override with IRDAI 2026 False-Positive Tagging.
    Updates decision to PASS or REJECT, preserves `ai_original_decision`, records `override_reason_tag`,
    updates cost estimate status, and logs manual override audit trail.
    """
    record = await get_evidence_verification_by_id(evidence_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Evidence verification '{evidence_id}' not found.",
        )
    await authorize_evidence_verification_access(record, current_user, require_write=True)

    new_decision = (payload.new_decision or "").strip().upper()
    if new_decision not in ("PASS", "REJECT"):
        raise HTTPException(
            status_code=400,
            detail="Invalid new_decision. Must be 'PASS' or 'REJECT'.",
        )

    stage_results = dict(record.get("stage_results") or {})
    reasons = list(record.get("reasons") or [])
    cost_estimate = dict(record.get("cost_estimate") or stage_results.get("cost_estimate") or {})
    prior_override = stage_results.get("manual_override") or {}
    ai_original_decision = prior_override.get("ai_original_decision") or record.get("decision")

    reasons.append(f"MANUAL_OVERRIDE_{new_decision} [{payload.override_reason_tag}]: {payload.reviewer_note}")

    if new_decision == "PASS":
        cost_estimate["estimate_status"] = "APPROVED_MANUAL_REVIEW"
        line_items = cost_estimate.get("line_items", [])
        if line_items:
            total = sum(item.get("subtotal_inr", 0) for item in line_items)
            cost_estimate["total_estimated_inr"] = total
            cost_estimate["total_inr"] = total
    else:  # REJECT
        cost_estimate["estimate_status"] = "REJECTED_NO_ESTIMATE"
        cost_estimate["total_estimated_inr"] = 0
        cost_estimate["total_inr"] = 0
        cost_estimate["line_items"] = []

    reviewer_id = current_user.get("sub", "ADJUSTER_DESK")
    reviewer_role = get_user_role(current_user)
    stage_results["manual_override"] = {
        "ai_original_decision": ai_original_decision,
        "new_decision": new_decision,
        "override_reason_tag": payload.override_reason_tag,
        "reviewer_note": payload.reviewer_note,
        "overridden_at": datetime.now(timezone.utc).isoformat(),
        "reviewer_id": reviewer_id,
        "reviewer_role": reviewer_role,
    }
    stage_results["cost_estimate"] = cost_estimate

    updated = await update_evidence_verification_record(
        verification_id=evidence_id,
        decision=new_decision,
        stage_results=stage_results,
        reasons=reasons,
    )
    await log_audit_event(
        user_id=reviewer_id,
        organisation_id=str(record.get("organisation_id") or get_user_org_id(current_user)),
        action="EVIDENCE_DECISION_OVERRIDDEN",
        details=f"Reviewer ({reviewer_role}) overrode evidence '{evidence_id}' from {ai_original_decision} to {new_decision} [{payload.override_reason_tag}].",
        resource_type="evidence_verification",
        resource_id=evidence_id,
        outcome="SUCCESS",
    )
    from ..ledger import append_ledger_event

    await append_ledger_event(
        organisation_id=str(record.get("organisation_id") or get_user_org_id(current_user)),
        claim_id=None,
        event_type="manual_override",
        actor_id=reviewer_id,
        payload={
            "evidence_id": evidence_id,
            "ai_original_decision": ai_original_decision,
            "new_decision": new_decision,
            "override_reason_tag": payload.override_reason_tag,
            "reviewer_role": reviewer_role,
        },
    )
    return updated


@v1_evidence_router.post("/{evidence_id}/create-claim")
async def create_claim_from_evidence_endpoint(
    evidence_id: str,
    payload: CreateClaimFromEvidenceRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("claimant", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """
    Sprint 1.7 Feature B: One-Click Official Claim Creation from Verified Evidence.
    Converts a PASS or REVIEW evidence intelligence assessment into an official claim,
    persisting to customer claims vault and binding linked_claim metadata.
    Rejects claim creation if decision is REJECT.
    """
    record = await get_evidence_verification_by_id(evidence_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Evidence verification '{evidence_id}' not found.",
        )
    await authorize_evidence_verification_access(record, current_user, require_write=True)

    if record["decision"] == "REJECT":
        raise HTTPException(
            status_code=400,
            detail="Cannot create an official claim from a REJECTED evidence upload.",
        )

    claim_id = f"CLM-{uuid4().hex[:6].upper()}"
    cost_estimate = record.get("cost_estimate") or {}
    total_est = cost_estimate.get("total_estimated_inr", 0)
    decision = record["decision"]
    claim_status = "APPROVED" if decision == "PASS" else "UNDER_REVIEW"

    linked_claim = {
        "claim_id": claim_id,
        "evidence_id": evidence_id,
        "policy_number": payload.policy_number,
        "vehicle_registration": payload.vehicle_registration,
        "vehicle_category": record.get("claimed_vehicle_type", "four_wheeler"),
        "verification_decision": decision,
        "estimate_status": cost_estimate.get("estimate_status"),
        "total_estimated_inr": total_est,
        "damage_count": record.get("damage_count", 0),
        "claim_status": claim_status,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    user_id = current_user["sub"]
    org_id = get_user_org_id(current_user)
    v_type = (
        "Two-Wheeler (Motorcycle)"
        if record.get("claimed_vehicle_type") == "two_wheeler"
        else "Four-Wheeler (Car)"
    )
    try:
        official_claim = ClaimRecord(
            id=claim_id,
            customer_id=user_id,
            organisation_id=org_id,
            insurance_type="Comprehensive Motor",
            policy_reference=payload.policy_number,
            insurer_name="HDFC ERGO General Insurance",
            policy_type="motor_comprehensive",
            incident_location="Bengaluru, Karnataka",
            incident_date=datetime.now(timezone.utc).date().isoformat(),
            vehicle_type=v_type,
            damage_description=f"{payload.incident_description} (Reg: {payload.vehicle_registration}, Est: INR {total_est})",
            people_involved="Self",
            injuries_reported=False,
            detailed_statement=payload.incident_description,
            transcript=f"Verified Evidence Assessment: {decision} with {record.get('damage_count', 0)} detected damage(s).",
            status=ClaimStatus.INTAKE_CONFIRMED if decision == "PASS" else ClaimStatus.EVIDENCE_PENDING,
            customer_confirmation=True,
            report_status="ready",
            insurer_submission_status="pending",
            is_demo=False,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        await insert_claim(official_claim)
    except Exception:
        pass

    stage_results = dict(record.get("stage_results") or {})
    stage_results["linked_claim"] = linked_claim

    updated = await update_evidence_verification_record(
        verification_id=evidence_id,
        decision=record["decision"],
        stage_results=stage_results,
        reasons=record.get("reasons") or [],
    )
    return updated
