"""
Customer Platform & Claims Vault Routes for ClaimSathi AI [S2.9][G-19][A3].
Enforces:
- Asymmetric rotating JWT access tokens (15m) + JWKS endpoint (`GET /.well-known/jwks.json`).
- Rotating `httpOnly` refresh token cookies with reuse family revocation (`POST /api/auth/refresh`).
- Double-submit cookie/header CSRF validation (`claimsathi_csrf` + `X-CSRF-Token`).
- DB-persisted salted HMAC-SHA256 OTP challenges (no plaintext OTP in DB or audit logs).
- DB-persisted sliding-window rate limits across register, request-otp, and login.
"""

from typing import Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from ..config import get_settings
from ..models import (
    RegisterRequest,
    LoginRequest,
    OTPRequest,
    AuthResponse,
    UserProfile,
    VaultSummaryResponse,
)
from ..auth import (
    REFRESH_COOKIE_NAME,
    create_access_token,
    verify_password,
    validate_password_strength,
    generate_otp_async,
    verify_otp_async,
    get_current_user,
    get_optional_user,
    get_user_org_id,
    get_user_role,
    check_login_rate_limit_async,
    record_login_failure_async,
    reset_login_attempts_async,
    enforce_sliding_rate_limit,
    generate_csrf_token,
    get_client_ip,
    set_auth_cookies,
    clear_auth_cookies,
    verify_csrf_double_submit,
    issue_refresh_token,
    rotate_refresh_token,
    revoke_refresh_token_family_by_raw_token,
)
from ..security import get_jwt_key_manager
from ..database import (
    create_user_account,
    get_user_by_identifier,
    get_user_primary_membership,
    get_user_profile,
    get_all_claims,
    get_claim_reports,
    get_user_audit_logs,
    log_audit_event,
)

router = APIRouter(prefix="/auth", tags=["Customer Platform & Vault"])
jwks_router = APIRouter(tags=["JWKS"])


@jwks_router.get("/.well-known/jwks.json")
async def get_jwks_endpoint(response: Response):
    """Publish active & rotated asymmetric public keys (RFC 7517 / RFC 8037 JWKS)."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return get_jwt_key_manager().get_jwks()


@router.post("/register", response_model=AuthResponse, status_code=201)
async def register_customer(
    request: RegisterRequest,
    http_request: Request,
    response: Response,
):
    """Register a new customer with a unique Customer ID (USR-XXXXXX) and consent records."""
    settings = get_settings()
    client_ip = get_client_ip(http_request)
    await enforce_sliding_rate_limit(
        f"register:ip:{client_ip}",
        max_requests=int(settings.register_rate_limit_max_per_ip),
        window_seconds=int(settings.rate_limit_window_seconds),
        detail="Too many registration requests from this IP. Please try again shortly.",
    )

    existing = await get_user_by_identifier(request.email)
    if existing:
        raise HTTPException(status_code=400, detail="An account with this email already exists.")

    validate_password_strength(request.password)

    profile = await create_user_account(
        name=request.name.strip(),
        email=request.email.strip().lower(),
        phone=request.phone.strip(),
        password=request.password,
        declared_insurer=request.declared_insurer,
        consents=request.consents,
    )
    token = create_access_token(
        customer_id=profile.customer_id,
        email=profile.email,
        name=profile.name,
        role=profile.role,
        org_id=profile.org_id,
    )
    raw_refresh, _ = await issue_refresh_token(
        user_id=profile.customer_id,
        organisation_id=profile.org_id,
        role=profile.role,
        ip=client_ip,
        user_agent=http_request.headers.get("user-agent", ""),
    )
    csrf_token = generate_csrf_token()
    set_auth_cookies(response, raw_refresh, csrf_token)

    await log_audit_event(
        user_id=profile.customer_id,
        organisation_id=profile.org_id,
        action="USER_REGISTERED",
        details=f"New customer registered: {profile.name} ({profile.customer_id})",
    )
    return AuthResponse(access_token=token, user=profile)


@router.post("/request-otp")
async def request_login_otp(request: OTPRequest, http_request: Request):
    """
    Generate a CSPRNG 6-digit verification OTP persisted hashed in PostgreSQL.
    Strictly rate-limited by both identifier and client IP. Never logs plaintext OTP.
    """
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"
    client_ip = get_client_ip(http_request)
    clean_id = (request.identifier or "").strip().lower()

    await enforce_sliding_rate_limit(
        f"otp:id:{clean_id}",
        max_requests=int(settings.otp_rate_limit_max_per_identifier),
        window_seconds=int(settings.rate_limit_window_seconds),
        detail="Too many OTP requests for this account. Please wait before requesting another code.",
    )
    await enforce_sliding_rate_limit(
        f"otp:ip:{client_ip}",
        max_requests=int(settings.otp_rate_limit_max_per_ip),
        window_seconds=int(settings.rate_limit_window_seconds),
        detail="Too many OTP requests from this IP address. Please wait before retrying.",
    )

    otp = await generate_otp_async(request.identifier, ip=client_ip)

    if not is_prod:
        resp: Dict[str, Any] = {
            "identifier": request.identifier,
            "otp_sent": False,
            "delivery_channel": "simulated_local",
            "demo_otp_code": otp,
            "message": "Verification OTP simulated locally (No SMS carrier provider configured).",
        }
    else:
        resp = {
            "identifier": request.identifier,
            "otp_sent": False,
            "delivery_channel": "unconfigured",
            "message": "OTP generated. Telephony SMS carrier integration is not configured in this environment.",
        }

    await log_audit_event(
        user_id=clean_id,
        action="OTP_REQUESTED",
        details=f"Hashed OTP challenge created for identifier {clean_id}",
    )
    return resp


@router.post("/login", response_model=AuthResponse)
async def login_customer(
    request: LoginRequest,
    http_request: Request,
    response: Response,
):
    """
    Authenticate customer by Email, Phone, or Customer ID.
    Issues a short-lived asymmetric access token (15m) + rotating `httpOnly` refresh cookie + CSRF cookie.
    """
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"
    client_ip = get_client_ip(http_request)

    await check_login_rate_limit_async(request.identifier, ip=client_ip)

    if request.demo_quick_login:
        if is_prod:
            raise HTTPException(
                status_code=403,
                detail="Demo quick login is disabled in production.",
            )
        user_row = await get_user_by_identifier(request.identifier) or await get_user_by_identifier("USR-100001")
    else:
        user_row = await get_user_by_identifier(request.identifier)

    if not user_row:
        await record_login_failure_async(request.identifier, ip=client_ip)
        await log_audit_event(
            user_id=request.identifier,
            action="LOGIN_FAILED",
            details=f"Login failed: Customer account not found for identifier '{request.identifier}'",
        )
        raise HTTPException(
            status_code=401,
            detail="Customer account not found. Please register or check your ID/email.",
        )

    if not request.demo_quick_login:
        if request.otp_code:
            if not await verify_otp_async(request.identifier, request.otp_code):
                await record_login_failure_async(request.identifier, ip=client_ip)
                await log_audit_event(
                    user_id=user_row["customer_id"],
                    action="LOGIN_FAILED_OTP",
                    details=f"Failed OTP verification for customer {user_row['customer_id']}",
                )
                raise HTTPException(
                    status_code=401,
                    detail="Invalid, locked, or expired OTP code. Please request a new OTP.",
                )
        elif request.password:
            if not verify_password(request.password, user_row["password_hash"]):
                await record_login_failure_async(request.identifier, ip=client_ip)
                await log_audit_event(
                    user_id=user_row["customer_id"],
                    action="LOGIN_FAILED_PASSWORD",
                    details=f"Incorrect password attempt for customer {user_row['customer_id']}",
                )
                raise HTTPException(status_code=401, detail="Incorrect password.")
        else:
            raise HTTPException(status_code=400, detail="Please provide either a password or an OTP code.")

    await reset_login_attempts_async(request.identifier, ip=client_ip)

    membership = await get_user_primary_membership(user_row["customer_id"])
    resolved_org_id = membership["organisation_id"]
    resolved_role = membership["role"]
    profile = await get_user_profile(user_row["customer_id"], org_id=resolved_org_id)
    await log_audit_event(
        user_id=profile.customer_id,
        organisation_id=resolved_org_id,
        action="USER_LOGIN",
        details=f"User {profile.name} ({profile.customer_id}) authenticated ({resolved_role} @ {resolved_org_id}).",
    )
    token = create_access_token(
        customer_id=profile.customer_id,
        email=profile.email,
        name=profile.name,
        role=resolved_role,
        org_id=resolved_org_id,
    )
    raw_refresh, _ = await issue_refresh_token(
        user_id=profile.customer_id,
        organisation_id=resolved_org_id,
        role=resolved_role,
        ip=client_ip,
        user_agent=http_request.headers.get("user-agent", ""),
    )
    csrf_token = generate_csrf_token()
    set_auth_cookies(response, raw_refresh, csrf_token)
    return AuthResponse(access_token=token, user=profile)


@router.post("/refresh", response_model=AuthResponse)
async def refresh_session_token(http_request: Request, response: Response):
    """
    Rotate the `httpOnly` refresh cookie and mint a fresh 15-minute asymmetric access token.
    Enforces double-submit CSRF (`claimsathi_csrf` == `X-CSRF-Token`) and revokes the entire
    token family if reuse of a rotated/revoked token is detected.
    """
    verify_csrf_double_submit(http_request)

    raw_refresh = http_request.cookies.get(REFRESH_COOKIE_NAME)
    if not raw_refresh:
        clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail="Missing refresh token cookie.")

    client_ip = get_client_ip(http_request)
    try:
        rotated = await rotate_refresh_token(
            raw_refresh,
            ip=client_ip,
            user_agent=http_request.headers.get("user-agent", ""),
        )
    except HTTPException:
        clear_auth_cookies(response)
        raise

    profile = await get_user_profile(rotated["user_id"], org_id=rotated["organisation_id"])
    if not profile:
        clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail="User account no longer exists.")

    access_token = create_access_token(
        customer_id=profile.customer_id,
        email=profile.email,
        name=profile.name,
        role=rotated["role"],
        org_id=rotated["organisation_id"],
    )
    new_csrf = generate_csrf_token()
    set_auth_cookies(response, rotated["raw_refresh_token"], new_csrf)
    return AuthResponse(access_token=access_token, user=profile)


@router.post("/logout")
async def logout_customer(
    http_request: Request,
    response: Response,
    current_user: Optional[Dict[str, Any]] = Depends(get_optional_user),
):
    """
    Log out customer, revoke refresh token family in PostgreSQL, and clear auth cookies.
    If a refresh cookie is present, enforces CSRF double-submit verification.
    """
    raw_refresh = http_request.cookies.get(REFRESH_COOKIE_NAME)
    if raw_refresh:
        verify_csrf_double_submit(http_request)
        revoked_uid = await revoke_refresh_token_family_by_raw_token(raw_refresh, reason="user_logout")
    else:
        revoked_uid = None

    if not current_user and not revoked_uid:
        raise HTTPException(
            status_code=401,
            detail="Authentication required to log out.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    clear_auth_cookies(response)
    customer_id = (current_user or {}).get("sub") or revoked_uid or "UNKNOWN"
    await log_audit_event(
        user_id=customer_id,
        action="USER_LOGOUT",
        details=f"Customer {customer_id} logged out and refresh token family revoked.",
    )
    return {"message": "Logged out successfully.", "customer_id": customer_id}


@router.get("/me", response_model=UserProfile)
async def get_current_customer_profile(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Get profile and consent status for the active customer."""
    customer_id = current_user.get("sub")
    profile = await get_user_profile(customer_id, org_id=get_user_org_id(current_user))
    if not profile:
        raise HTTPException(
            status_code=404,
            detail=f"Customer profile for '{customer_id}' not found.",
        )
    return profile


@router.get("/vault", response_model=VaultSummaryResponse)
async def get_customer_claims_vault(
    customer_id: Optional[str] = Query(None),
    current_user: Dict[str, Any] = Depends(get_current_user),
):
    """Customer Claims Vault scoped strictly to the verified authenticated customer."""
    verified_uid = current_user["sub"]
    caller_org_id = get_user_org_id(current_user)
    caller_role = get_user_role(current_user)
    profile = await get_user_profile(verified_uid, org_id=caller_org_id)
    if not profile:
        raise HTTPException(
            status_code=404,
            detail=f"Customer profile '{verified_uid}' not found.",
        )

    raw_claims = await get_all_claims(
        customer_id=verified_uid,
        org_id=caller_org_id,
        actor_id=verified_uid,
        actor_role=caller_role,
    )
    claims = [
        c.model_copy(
            update={"motor_claim_form": c.motor_claim_form.masked_copy(mask_all_sensitive=True)}
        )
        if c.motor_claim_form
        else c
        for c in raw_claims
    ]
    recent_reports = []
    for c in claims:
        rpts = await get_claim_reports(c.id)
        for r in rpts:
            recent_reports.append({
                "report_id": r["report_id"],
                "claim_id": r["claim_id"],
                "version": r["version"],
                "generated_at": r["generated_at"],
                "pdf_download_url": r["pdf_download_url"],
                "json_download_url": r["json_download_url"],
            })

    audit_logs = await get_user_audit_logs(verified_uid, limit=25)
    return VaultSummaryResponse(
        user=profile,
        total_cases=len(claims),
        claims=claims,
        recent_reports=recent_reports,
        audit_logs=audit_logs,
    )
