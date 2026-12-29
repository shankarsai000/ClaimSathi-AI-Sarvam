"""Multi-Org B2B Filer Workspace: Onboarding, Staff, Safe Branding & On-Behalf OTP Consent [S5.1][G-01].

Endpoints:
- POST  /api/v1/organisations/onboard                          — Self-serve org + org_admin signup
- GET   /api/v1/organisations/{org_id}                         — Org profile & safe branding
- GET   /api/v1/organisations/{org_id}/staff                   — Staff memberships (org-scoped)
- POST  /api/v1/organisations/{org_id}/staff                   — Invite/create staff member (filer/adjuster/...)
- PATCH /api/v1/organisations/{org_id}/memberships/{user_id}   — Update role/status
- PATCH /api/v1/organisations/{org_id}/branding                — Safe white-label branding (no raw HTML/CSS)
- GET   /api/v1/organisations/{org_id}/claims                  — Filterable org claims table (triage/delayed/quarantined)
- POST  /api/v1/organisations/{org_id}/claims/on-behalf        — File claim on behalf of customer w/ OTP consent link
- POST  /api/v1/organisations/on-behalf/{claim_id}/verify-otp  — Customer OTP verification (attributes ledger consent to filer + customer OTP)
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from ..auth import (
    create_access_token,
    enforce_sliding_rate_limit,
    generate_csrf_token,
    get_client_ip,
    get_current_user,
    get_user_org_id,
    get_user_role,
    hash_password,
    issue_refresh_token,
    set_auth_cookies,
    validate_password_strength,
)
from ..authorization import require_roles
from ..config import get_settings
from ..database import (
    get_all_claims,
    get_claim,
    get_claim_evidence,
    get_db_conn,
    get_db_tx,
    insert_claim,
    log_audit_event,
)
from ..decisions.consistency import evaluate_story_damage_consistency
from ..decisions.triage_engine import evaluate_triage
from ..evidence.vehicle_identity import mask_pii_value
from ..i18n import get_privacy_notice
from ..ledger import append_ledger_event
from ..models import ClaimRecord, ClaimStatus, UserConsentInput

v1_organisations_router = APIRouter(prefix="/v1/organisations", tags=["B2B Filer Workspace (S5.1)"])

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_SLUG_CLEAN_RE = re.compile(r"[^A-Z0-9]+")
_STAFF_ALLOWED_ROLES = frozenset({"filer", "adjuster", "surveyor", "reviewer", "org_admin", "auditor_readonly"})
_STAFF_ALLOWED_STATUSES = frozenset({"active", "suspended"})


class OrganisationOnboardRequest(BaseModel):
    org_name: str = Field(..., min_length=2, max_length=120)
    org_type: str = Field(default="garage", pattern="^(garage|fleet|agent|insurer|surveyor_firm)$")
    admin_name: str = Field(..., min_length=2, max_length=120)
    admin_email: str = Field(..., min_length=3, max_length=120)
    admin_phone: str = Field(..., min_length=8, max_length=20)
    password: str = Field(..., min_length=4, max_length=128)
    brand_primary_hex: str = Field(default="#2563EB")
    support_footer_text: Optional[str] = Field(default=None, max_length=200)


class StaffInviteRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    email: str = Field(..., min_length=3, max_length=120)
    phone: str = Field(..., min_length=8, max_length=20)
    password: str = Field(..., min_length=4, max_length=128)
    role: str = Field(default="filer")


class MembershipUpdateRequest(BaseModel):
    role: Optional[str] = None
    status: Optional[str] = None


class BrandingUpdateRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=120)
    brand_primary_hex: Optional[str] = None
    brand_logo_key: Optional[str] = Field(default=None, max_length=256)
    support_footer_text: Optional[str] = Field(default=None, max_length=200)


class OnBehalfClaimCreateRequest(BaseModel):
    customer_phone: str = Field(..., min_length=8, max_length=20)
    customer_email: Optional[str] = Field(default=None, max_length=120)
    policy_reference: str = Field(..., min_length=2, max_length=100)
    insurer_name: str = Field(default="Bharat General Insurance", max_length=120)
    policy_type: str = Field(default="Comprehensive Motor Policy", max_length=120)
    incident_date: str = Field(..., min_length=4, max_length=32)
    incident_location: str = Field(..., min_length=2, max_length=200)
    vehicle_type: str = Field(default="car", max_length=32)
    vehicle_make_model: Optional[str] = Field(default=None, max_length=120)
    claimed_registration: Optional[str] = Field(default=None, max_length=32)
    damage_description: str = Field(..., min_length=3, max_length=1000)
    language: str = Field(default="en-IN")


class OnBehalfOtpVerifyRequest(BaseModel):
    link_token: str = Field(..., min_length=8, max_length=128)
    otp_code: str = Field(..., min_length=4, max_length=12)
    language: str = Field(default="en-IN")


def _sanitize_plain_text(val: Optional[str]) -> Optional[str]:
    if val is None:
        return None
    cleaned = re.sub(r"[<>]", "", val).strip()
    return cleaned or None


def _validate_hex_color(hex_color: str) -> str:
    raw = (hex_color or "").strip()
    if not _HEX_COLOR_RE.match(raw):
        raise HTTPException(
            status_code=400,
            detail="brand_primary_hex must be a strict 6-digit hex color (e.g. #2563EB).",
        )
    return raw.upper()


def _validate_logo_key(logo_key: Optional[str]) -> Optional[str]:
    if logo_key is None or not logo_key.strip():
        return None
    raw = logo_key.strip()
    low = raw.lower()
    if ".." in raw or "<" in raw or ">" in raw or low.startswith(("javascript:", "data:", "vbscript:")):
        raise HTTPException(status_code=400, detail="Unsafe brand_logo_key rejected.")
    if not re.match(r"^(https://|[A-Za-z0-9_\-/\.]+)$", raw):
        raise HTTPException(status_code=400, detail="brand_logo_key must be an S3 key or https:// URL.")
    return raw


def _hmac_secret_hash(value: str) -> str:
    secret = get_settings().get_jwt_secret().encode("utf-8")
    return hmac.new(secret, value.encode("utf-8"), hashlib.sha256).hexdigest()


def _assert_same_org_or_platform_admin(org_id: str, current_user: Dict[str, Any]) -> None:
    role = get_user_role(current_user)
    user_org = get_user_org_id(current_user)
    if role != "platform_admin" and user_org != org_id:
        raise HTTPException(
            status_code=403,
            detail="Access denied: caller belongs to a different organisation.",
        )


def _org_row_to_dict(row: Any, member_count: int = 0) -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "org_type": str(row["org_type"]),
        "status": str(row["status"]),
        "processing_mode": str(row.get("processing_mode") or "standard") if isinstance(row, dict) else str(row["processing_mode"] if "processing_mode" in row.keys() else "standard"),
        "display_name": row["display_name"] or row["name"],
        "brand_primary_hex": row["brand_primary_hex"] or "#2563EB",
        "brand_logo_key": row["brand_logo_key"],
        "support_footer_text": row["support_footer_text"],
        "member_count": member_count,
    }


@v1_organisations_router.post("/onboard", status_code=201)
async def onboard_organisation_endpoint(
    payload: OrganisationOnboardRequest,
    http_request: Request,
    response: Response,
):
    """Self-serve B2B organisation signup creating org + founding org_admin + safe branding."""
    settings = get_settings()
    client_ip = get_client_ip(http_request)
    await enforce_sliding_rate_limit(
        f"org_onboard:ip:{client_ip}",
        max_requests=int(settings.register_rate_limit_max_per_ip),
        window_seconds=int(settings.rate_limit_window_seconds),
        detail="Too many organisation onboarding requests. Please try again shortly.",
    )
    validate_password_strength(payload.password)
    primary_hex = _validate_hex_color(payload.brand_primary_hex)
    display_name = _sanitize_plain_text(payload.org_name) or payload.org_name.strip()
    footer = _sanitize_plain_text(payload.support_footer_text)
    admin_email = payload.admin_email.strip().lower()

    slug = _SLUG_CLEAN_RE.sub("-", display_name.upper()).strip("-")[:12] or "ORG"
    org_id = f"ORG-{slug}-{uuid4().hex[:6].upper()}"
    user_id = f"USR-{uuid4().hex[:8].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    pw_hash = hash_password(payload.password)

    async with get_db_tx(org_id=org_id, role="system", enforce_app_role=False) as conn:
        existing_email = await conn.fetchval("SELECT 1 FROM users WHERE LOWER(email) = $1", admin_email)
        if existing_email:
            raise HTTPException(status_code=400, detail="An account with this email already exists.")

        await conn.execute(
            """
            INSERT INTO organisations (
                id, name, org_type, status, processing_mode, display_name,
                brand_primary_hex, support_footer_text, created_at
            ) VALUES ($1,$2,$3,'active','standard',$4,$5,$6,$7)
            """,
            org_id,
            display_name,
            payload.org_type,
            display_name,
            primary_hex,
            footer,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO users (
                customer_id, name, email, phone, password_hash, declared_insurer, created_at
            ) VALUES ($1,$2,$3,$4,$5,$6,$7)
            """,
            user_id,
            payload.admin_name.strip(),
            admin_email,
            payload.admin_phone.strip(),
            pw_hash,
            display_name,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO memberships (user_id, organisation_id, role, status, created_at)
            VALUES ($1,$2,'org_admin','active',$3)
            """,
            user_id,
            org_id,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO user_consents (
                consent_id, user_id, organisation_id,
                data_processing_consent, evidence_screening_consent, retention_policy_acknowledged, consented_at
            ) VALUES ($1,$2,$3,1,1,1,$4)
            """,
            f"CNS-{uuid4().hex[:8].upper()}",
            user_id,
            org_id,
            now_iso,
        )

    access_token = create_access_token(
        customer_id=user_id,
        email=admin_email,
        name=payload.admin_name.strip(),
        role="org_admin",
        org_id=org_id,
    )
    raw_refresh, _ = await issue_refresh_token(
        user_id=user_id,
        organisation_id=org_id,
        role="org_admin",
        ip=client_ip,
        user_agent=http_request.headers.get("user-agent", ""),
    )
    set_auth_cookies(response, raw_refresh, generate_csrf_token())

    await log_audit_event(
        user_id=user_id,
        organisation_id=org_id,
        action="ORGANISATION_ONBOARDED",
        details=f"Self-serve onboarding completed for '{display_name}' ({org_id}).",
        resource_type="organisation",
        resource_id=org_id,
        outcome="SUCCESS",
    )

    return {
        "organisation": {
            "id": org_id,
            "name": display_name,
            "org_type": payload.org_type,
            "display_name": display_name,
            "brand_primary_hex": primary_hex,
            "brand_logo_key": None,
            "support_footer_text": footer,
        },
        "user": {
            "customer_id": user_id,
            "name": payload.admin_name.strip(),
            "email": admin_email,
            "phone": payload.admin_phone.strip(),
            "declared_insurer": display_name,
            "role": "org_admin",
            "org_id": org_id,
        },
        "access_token": access_token,
        "token_type": "bearer",
    }


@v1_organisations_router.get("/{org_id}")
async def get_organisation_endpoint(
    org_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    _assert_same_org_or_platform_admin(org_id, current_user)
    async with get_db_conn() as conn:
        row = await conn.fetchrow("SELECT * FROM organisations WHERE id = $1", org_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"Organisation '{org_id}' not found.")
        cnt = await conn.fetchval("SELECT COUNT(*) FROM memberships WHERE organisation_id = $1", org_id)
    return _org_row_to_dict(row, member_count=int(cnt or 0))


@v1_organisations_router.get("/{org_id}/staff")
async def list_organisation_staff_endpoint(
    org_id: str,
    current_user: Dict[str, Any] = Depends(
        require_roles("org_admin", "platform_admin", "reviewer", "adjuster", "surveyor", "filer", "auditor_readonly")
    ),
):
    _assert_same_org_or_platform_admin(org_id, current_user)
    async with get_db_conn() as conn:
        rows = await conn.fetch(
            """
            SELECT m.user_id, m.organisation_id, m.role, m.status, m.created_at, u.name, u.email, u.phone
            FROM memberships m
            JOIN users u ON u.customer_id = m.user_id
            WHERE m.organisation_id = $1
            ORDER BY m.created_at ASC
            """,
            org_id,
        )
    return {
        "organisation_id": org_id,
        "staff": [
            {
                "user_id": str(r["user_id"]),
                "name": str(r["name"]),
                "email": str(r["email"]),
                "phone_masked": mask_pii_value(str(r["phone"]), 4),
                "role": str(r["role"]),
                "status": str(r["status"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ],
    }


@v1_organisations_router.post("/{org_id}/staff", status_code=201)
async def invite_organisation_staff_endpoint(
    org_id: str,
    payload: StaffInviteRequest,
    current_user: Dict[str, Any] = Depends(require_roles("org_admin", "platform_admin")),
):
    _assert_same_org_or_platform_admin(org_id, current_user)
    norm_role = payload.role.strip().lower()
    if norm_role not in _STAFF_ALLOWED_ROLES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid staff role '{payload.role}'. Allowed: {sorted(_STAFF_ALLOWED_ROLES)}.",
        )
    validate_password_strength(payload.password)
    email_low = payload.email.strip().lower()
    user_id = f"USR-{uuid4().hex[:8].upper()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    pw_hash = hash_password(payload.password)

    async with get_db_tx(org_id=org_id, role="system", enforce_app_role=False) as conn:
        org_name = await conn.fetchval("SELECT name FROM organisations WHERE id = $1", org_id)
        if not org_name:
            raise HTTPException(status_code=404, detail=f"Organisation '{org_id}' not found.")
        existing_uid = await conn.fetchval("SELECT customer_id FROM users WHERE LOWER(email) = $1", email_low)
        if existing_uid:
            user_id = str(existing_uid)
        else:
            await conn.execute(
                """
                INSERT INTO users (customer_id, name, email, phone, password_hash, declared_insurer, created_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7)
                """,
                user_id,
                payload.name.strip(),
                email_low,
                payload.phone.strip(),
                pw_hash,
                str(org_name),
                now_iso,
            )
        await conn.execute(
            """
            INSERT INTO memberships (user_id, organisation_id, role, status, created_at)
            VALUES ($1,$2,$3,'active',$4)
            ON CONFLICT (user_id, organisation_id)
            DO UPDATE SET role = EXCLUDED.role, status = 'active', updated_at = $4
            """,
            user_id,
            org_id,
            norm_role,
            now_iso,
        )

    await log_audit_event(
        user_id=current_user["sub"],
        organisation_id=org_id,
        action="ORG_STAFF_INVITED",
        details=f"Added staff user '{user_id}' with role='{norm_role}' to org '{org_id}'.",
        resource_type="membership",
        resource_id=user_id,
        outcome="SUCCESS",
    )
    return {
        "user_id": user_id,
        "organisation_id": org_id,
        "name": payload.name.strip(),
        "email": email_low,
        "role": norm_role,
        "status": "active",
    }


@v1_organisations_router.patch("/{org_id}/memberships/{user_id}")
async def update_membership_endpoint(
    org_id: str,
    user_id: str,
    payload: MembershipUpdateRequest,
    current_user: Dict[str, Any] = Depends(require_roles("org_admin", "platform_admin")),
):
    _assert_same_org_or_platform_admin(org_id, current_user)
    if payload.role is None and payload.status is None:
        raise HTTPException(status_code=400, detail="Provide at least one of 'role' or 'status'.")
    if payload.role is not None and payload.role.strip().lower() not in _STAFF_ALLOWED_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role '{payload.role}'.")
    if payload.status is not None and payload.status.strip().lower() not in _STAFF_ALLOWED_STATUSES:
        raise HTTPException(status_code=400, detail=f"Invalid status '{payload.status}'.")

    now_iso = datetime.now(timezone.utc).isoformat()
    async with get_db_tx(org_id=org_id, role="system", enforce_app_role=False) as conn:
        existing = await conn.fetchrow(
            "SELECT role, status FROM memberships WHERE organisation_id = $1 AND user_id = $2",
            org_id,
            user_id,
        )
        if not existing:
            raise HTTPException(status_code=404, detail="Membership not found.")
        new_role = payload.role.strip().lower() if payload.role is not None else str(existing["role"])
        new_status = payload.status.strip().lower() if payload.status is not None else str(existing["status"])
        await conn.execute(
            """
            UPDATE memberships SET role = $1, status = $2, updated_at = $3
            WHERE organisation_id = $4 AND user_id = $5
            """,
            new_role,
            new_status,
            now_iso,
            org_id,
            user_id,
        )
    return {"user_id": user_id, "organisation_id": org_id, "role": new_role, "status": new_status}


@v1_organisations_router.patch("/{org_id}/branding")
async def update_organisation_branding_endpoint(
    org_id: str,
    payload: BrandingUpdateRequest,
    current_user: Dict[str, Any] = Depends(require_roles("org_admin", "platform_admin")),
):
    _assert_same_org_or_platform_admin(org_id, current_user)
    async with get_db_tx(org_id=org_id, role="system", enforce_app_role=False) as conn:
        row = await conn.fetchrow("SELECT * FROM organisations WHERE id = $1", org_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"Organisation '{org_id}' not found.")

        display_name = (
            _sanitize_plain_text(payload.display_name)
            if payload.display_name is not None
            else (row["display_name"] or row["name"])
        )
        brand_hex = (
            _validate_hex_color(payload.brand_primary_hex)
            if payload.brand_primary_hex is not None
            else (row["brand_primary_hex"] or "#2563EB")
        )
        logo_key = (
            _validate_logo_key(payload.brand_logo_key)
            if payload.brand_logo_key is not None
            else row["brand_logo_key"]
        )
        footer = (
            _sanitize_plain_text(payload.support_footer_text)
            if payload.support_footer_text is not None
            else row["support_footer_text"]
        )
        now_iso = datetime.now(timezone.utc).isoformat()
        updated = await conn.fetchrow(
            """
            UPDATE organisations
            SET display_name = $1,
                brand_primary_hex = $2,
                brand_logo_key = $3,
                support_footer_text = $4,
                updated_at = $5
            WHERE id = $6
            RETURNING *
            """,
            display_name,
            brand_hex,
            logo_key,
            footer,
            now_iso,
            org_id,
        )
    return _org_row_to_dict(updated)


@v1_organisations_router.get("/{org_id}/claims")
async def list_organisation_claims_endpoint(
    org_id: str,
    triage_status: Optional[str] = Query(default=None),
    delayed: Optional[bool] = Query(default=None),
    quarantined: Optional[bool] = Query(default=None),
    current_user: Dict[str, Any] = Depends(
        require_roles("filer", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin", "auditor_readonly")
    ),
):
    _assert_same_org_or_platform_admin(org_id, current_user)
    claims = await get_all_claims(
        org_id=org_id,
        actor_id=current_user["sub"],
        actor_role=get_user_role(current_user),
    )

    on_behalf_map: Dict[str, Dict[str, Any]] = {}
    async with get_db_conn() as conn:
        ob_rows = await conn.fetch(
            "SELECT claim_id, filer_user_id, consent_status, customer_phone_masked FROM on_behalf_claims WHERE organisation_id = $1",
            org_id,
        )
        for r in ob_rows:
            on_behalf_map[str(r["claim_id"])] = {
                "filer_user_id": str(r["filer_user_id"]),
                "consent_status": str(r["consent_status"]),
                "customer_phone_masked": str(r["customer_phone_masked"]),
            }

    results: List[Dict[str, Any]] = []
    for c in claims:
        ev_list = await get_claim_evidence(c.id)
        is_delayed = any(bool(getattr(e, "delayed_upload", False)) for e in ev_list)
        is_quarantined = any(bool(getattr(e, "quarantined", False)) for e in ev_list)
        if delayed is not None and is_delayed != delayed:
            continue
        if quarantined is not None and is_quarantined != quarantined:
            continue
        mform = getattr(c, "motor_claim_form", None)
        est_high = float(getattr(mform, "approx_estimated_repair_cost_inr", 0) or 0) * 1.15 if mform else 0.0
        consistency = evaluate_story_damage_consistency(c.damage_description or "", [])
        triage = evaluate_triage(
            {
                "estimate_band_high_inr": est_high,
                "story_consistency": consistency["status"],
                "delayed_upload_present": is_delayed,
                "quarantined_file_present": is_quarantined,
                "evidence_count": len(ev_list),
            }
        )
        if triage_status and triage["outcome"] != triage_status.strip().lower():
            continue
        results.append(
            {
                "claim_id": c.id,
                "organisation_id": c.organisation_id,
                "policy_reference": c.policy_reference,
                "vehicle_type": c.vehicle_type,
                "vehicle_make_model": c.vehicle_make_model,
                "status": c.status.value if hasattr(c.status, "value") else str(c.status),
                "triage_outcome": triage["outcome"],
                "delayed_upload": is_delayed,
                "quarantined": is_quarantined,
                "evidence_count": len(ev_list),
                "on_behalf": on_behalf_map.get(c.id),
                "created_at": c.created_at.isoformat() if hasattr(c.created_at, "isoformat") else str(c.created_at),
            }
        )

    return {"organisation_id": org_id, "total": len(results), "claims": results}


@v1_organisations_router.post("/{org_id}/claims/on-behalf", status_code=201)
async def create_on_behalf_claim_endpoint(
    org_id: str,
    payload: OnBehalfClaimCreateRequest,
    current_user: Dict[str, Any] = Depends(
        require_roles("filer", "adjuster", "surveyor", "reviewer", "org_admin", "platform_admin")
    ),
):
    """File a claim on behalf of a vehicle owner, entering 'awaiting_customer_otp_consent'."""
    _assert_same_org_or_platform_admin(org_id, current_user)
    filer_id = str(current_user["sub"])
    claim_id = f"CS-OB-{uuid4().hex[:8].upper()}"

    claim = await insert_claim(
        ClaimRecord(
            id=claim_id,
            customer_id=filer_id,
            organisation_id=org_id,
            policy_reference=payload.policy_reference.strip(),
            claimed_registration=payload.claimed_registration,
            insurer_name=payload.insurer_name.strip(),
            policy_type=payload.policy_type.strip(),
            incident_date=payload.incident_date.strip(),
            incident_location=payload.incident_location.strip(),
            vehicle_type=payload.vehicle_type.strip().lower(),
            vehicle_make_model=payload.vehicle_make_model,
            damage_description=payload.damage_description.strip(),
            transcript=payload.damage_description.strip(),
            people_involved="1",
            injuries_reported="none",
            status=ClaimStatus.INTAKE_IN_PROGRESS,
        )
    )

    link_token = secrets.token_urlsafe(24)
    otp_code = f"{secrets.randbelow(900000) + 100000}"
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=15)
    phone_masked = mask_pii_value(payload.customer_phone.strip(), 4)
    email_masked = mask_pii_value(payload.customer_email.strip(), 4) if payload.customer_email else None

    async with get_db_tx(org_id=org_id, role="system", enforce_app_role=False) as conn:
        await conn.execute(
            """
            INSERT INTO on_behalf_claims (
                claim_id, organisation_id, filer_user_id, customer_phone_masked, customer_email_masked,
                link_token_hash, otp_token_hash, otp_expires_at, consent_status
            ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,'awaiting_customer_otp_consent')
            """,
            claim.id,
            org_id,
            filer_id,
            phone_masked,
            email_masked,
            _hmac_secret_hash(link_token),
            _hmac_secret_hash(otp_code),
            expires_at,
        )

    await log_audit_event(
        user_id=filer_id,
        organisation_id=org_id,
        claim_id=claim.id,
        action="ON_BEHALF_CLAIM_CREATED",
        details=f"Filer '{filer_id}' initiated on-behalf claim '{claim.id}' awaiting customer OTP consent.",
        resource_type="claim",
        resource_id=claim.id,
        outcome="SUCCESS",
    )

    resp: Dict[str, Any] = {
        "claim_id": claim.id,
        "organisation_id": org_id,
        "filer_user_id": filer_id,
        "consent_status": "awaiting_customer_otp_consent",
        "masked_phone": phone_masked,
        "consent_link": f"/workspace?on_behalf_claim={claim.id}&link_token={link_token}",
        "link_token": link_token,
        "expires_at": expires_at.isoformat(),
    }
    if not get_settings().is_production:
        resp["dev_otp_code"] = otp_code
    return resp


@v1_organisations_router.post("/on-behalf/{claim_id}/verify-otp")
async def verify_on_behalf_customer_otp_endpoint(
    claim_id: str,
    payload: OnBehalfOtpVerifyRequest,
):
    """Customer verifies single-use link token + OTP, attributing ledger consent to BOTH filer & customer."""
    async with get_db_tx(role="system", enforce_app_role=False) as conn:
        row = await conn.fetchrow("SELECT * FROM on_behalf_claims WHERE claim_id = $1", claim_id)
        if not row:
            raise HTTPException(status_code=404, detail=f"On-behalf claim '{claim_id}' not found.")

        if str(row["consent_status"]) == "consented":
            return {
                "claim_id": claim_id,
                "consent_status": "consented",
                "consent_ledger_id": row["consent_ledger_id"],
                "ledger_entry_seq": int(row["consent_ledger_seq"]) if row["consent_ledger_seq"] is not None else None,
                "filer_user_id": str(row["filer_user_id"]),
                "already_consented": True,
            }

        now_dt = datetime.now(timezone.utc)
        if row["otp_expires_at"] <= now_dt:
            await conn.execute("UPDATE on_behalf_claims SET consent_status = 'expired' WHERE claim_id = $1", claim_id)
            raise HTTPException(status_code=400, detail="On-behalf OTP consent link has expired.")

        if int(row["otp_attempts"] or 0) >= 5:
            raise HTTPException(status_code=429, detail="Maximum OTP verification attempts exceeded.")

        await conn.execute(
            "UPDATE on_behalf_claims SET otp_attempts = otp_attempts + 1 WHERE claim_id = $1",
            claim_id,
        )

        link_ok = hmac.compare_digest(_hmac_secret_hash(payload.link_token.strip()), str(row["link_token_hash"]))
        otp_ok = hmac.compare_digest(_hmac_secret_hash(payload.otp_code.strip()), str(row["otp_token_hash"]))
        if not (link_ok and otp_ok):
            raise HTTPException(status_code=401, detail="Invalid consent link token or OTP code.")

        notice = get_privacy_notice(payload.language)
        consent_id = f"CNS-OB-{uuid4().hex[:8].upper()}"
        otp_ref = f"OTP-{hashlib.sha256(payload.otp_code.strip().encode('utf-8')).hexdigest()[:12].upper()}"
        org_id = str(row["organisation_id"])
        filer_id = str(row["filer_user_id"])

        entry = await append_ledger_event(
            organisation_id=org_id,
            claim_id=claim_id,
            event_type="consent_recorded",
            actor_id=f"customer_otp:{otp_ref}",
            payload={
                "consent_id": consent_id,
                "consent_type": "dpdp_intake",
                "on_behalf_of_customer": True,
                "filer_user_id": filer_id,
                "otp_reference": otp_ref,
                "customer_phone_masked": str(row["customer_phone_masked"]),
                "shown_or_played_hash": notice["sha256"],
                "language": notice["language"],
                "privacy_notice_version": notice["privacy_notice_version"],
                "timestamp": now_dt.isoformat(),
                "withdrawn": False,
            },
            conn=conn,
        )

        await conn.execute(
            """
            UPDATE on_behalf_claims
            SET consent_status = 'consented',
                consent_ledger_id = $1,
                consent_ledger_seq = $2,
                consented_at = $3
            WHERE claim_id = $4
            """,
            consent_id,
            int(entry["seq"]),
            now_dt,
            claim_id,
        )

    await log_audit_event(
        user_id=filer_id,
        organisation_id=org_id,
        claim_id=claim_id,
        action="ON_BEHALF_CUSTOMER_CONSENT_VERIFIED",
        details=f"Customer OTP consent '{consent_id}' verified for on-behalf claim '{claim_id}' filed by '{filer_id}'.",
        resource_type="claim",
        resource_id=claim_id,
        outcome="SUCCESS",
    )

    return {
        "claim_id": claim_id,
        "organisation_id": org_id,
        "filer_user_id": filer_id,
        "consent_status": "consented",
        "consent_ledger_id": consent_id,
        "otp_reference": otp_ref,
        "ledger_entry_seq": int(entry["seq"]),
        "consented_at": now_dt.isoformat(),
    }
