"""
Authentication, Authorization & Security Module for ClaimSathi AI [S2.9][G-19][A3].
Provides:
- PBKDF2-HMAC-SHA256 password hashing with constant-time verification.
- Asymmetric rotating JWT access tokens & ephemeral media tickets (`EdDSA`/`RS256` + `kid` + JWKS).
- Short-lived access tokens (15m) + rotating `httpOnly` refresh cookies with reuse family revocation.
- Double-submit cookie/header CSRF verification (`claimsathi_csrf` + `X-CSRF-Token`).
- PostgreSQL-persisted salted HMAC-SHA256 OTP challenges (TTL, 3-attempt lockout, single-use).
- PostgreSQL-persisted sliding-window rate limiting across auth & handoff routes.
- Bearer-only Authorization header extraction (`?token=` query param retired).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional, Tuple
from uuid import uuid4

import psycopg
from fastapi import Header, HTTPException, Request, Response

from .config import get_settings
from .security.jwt_keys import get_jwt_key_manager

REFRESH_COOKIE_NAME = "claimsathi_refresh_token"
CSRF_COOKIE_NAME = "claimsathi_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"

DEFAULT_ORG_ID = "ORG-DEFAULT"

CANONICAL_ROLES = frozenset({
    "claimant",
    "adjuster",
    "surveyor",
    "reviewer",
    "org_admin",
    "platform_admin",
    "auditor_readonly",
})

# B2B workspace role extension preserving the 7 base RBAC roles (S5.1)
WORKSPACE_ROLES = CANONICAL_ROLES | frozenset({"filer"})
ORG_FILER_ROLES = frozenset({
    "filer",
    "adjuster",
    "surveyor",
    "reviewer",
    "org_admin",
    "platform_admin",
})

ORG_STAFF_READ_ROLES = frozenset({
    "adjuster",
    "surveyor",
    "reviewer",
    "org_admin",
    "platform_admin",
    "auditor_readonly",
})

PRIVILEGED_REVIEWER_ROLES = frozenset({
    "adjuster",
    "surveyor",
    "reviewer",
    "org_admin",
    "platform_admin",
})

_ROLE_ALIASES = {
    "customer": "claimant",
    "auditor": "auditor_readonly",
}


# ── Password Hashing & Verification ─────────────────────────────────
def hash_password(password: str, salt: Optional[str] = None) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256 with 100,000 rounds."""
    if not salt:
        salt = base64.urlsafe_b64encode(os.urandom(16)).decode("ascii").rstrip("=")
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    digest = base64.urlsafe_b64encode(dk).decode("ascii").rstrip("=")
    return f"pbkdf2_sha256${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify plaintext password against stored PBKDF2 hash using constant-time comparison."""
    if not stored_hash or "$" not in stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3:
        return False
    _, salt, _ = parts
    computed = hash_password(password, salt=salt)
    return hmac.compare_digest(computed, stored_hash)


def validate_password_strength(password: str) -> None:
    """
    Validate password complexity against corporate security standards.
    In production: Requires min 8 characters with uppercase, lowercase, and numeric digits.
    In development: Requires min 4 characters.
    """
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"

    if not password:
        raise HTTPException(status_code=400, detail="Password cannot be empty.")

    if is_prod:
        if len(password) < 8:
            raise HTTPException(
                status_code=400,
                detail="Password must be at least 8 characters long in production.",
            )
        has_upper = any(c.isupper() for c in password)
        has_lower = any(c.islower() for c in password)
        has_digit = any(c.isdigit() for c in password)
        if not (has_upper and has_lower and has_digit):
            raise HTTPException(
                status_code=400,
                detail="Password must contain at least one uppercase letter, one lowercase letter, and one number.",
            )
    else:
        if len(password) < 4:
            raise HTTPException(
                status_code=400,
                detail="Password must be at least 4 characters long.",
            )


# ── Role & Organisation Helpers ─────────────────────────────────────
def normalize_role(role: Optional[str], *, strict: bool = False) -> str:
    """Normalize a user role against canonical 7-role RBAC plus B2B workspace 'filer' role."""
    cleaned = str(role or "claimant").strip().lower() or "claimant"
    cleaned = _ROLE_ALIASES.get(cleaned, cleaned)
    if cleaned not in WORKSPACE_ROLES:
        if strict:
            raise ValueError(f"Unsupported role '{role}'. Expected one of: {sorted(WORKSPACE_ROLES)}")
        return "claimant"
    return cleaned


def get_user_role(user: Optional[Dict[str, Any]]) -> str:
    """Return normalized lowercase role from decoded JWT claims (defaults to 'claimant')."""
    if not user:
        return "anonymous"
    raw = str(user.get("role") or "claimant").strip().lower()
    raw = _ROLE_ALIASES.get(raw, raw)
    return raw if raw in WORKSPACE_ROLES else "claimant"


def get_user_org_id(user: Optional[Dict[str, Any]]) -> str:
    """Return organisation identifier from decoded JWT claims (defaults to ORG-DEFAULT)."""
    if not user:
        return DEFAULT_ORG_ID
    return str(user.get("org_id") or DEFAULT_ORG_ID).strip() or DEFAULT_ORG_ID


def is_privileged_reviewer(user: Optional[Dict[str, Any]]) -> bool:
    """Return True only when caller holds an insurer adjuster, surveyor, reviewer, or admin role."""
    return get_user_role(user) in PRIVILEGED_REVIEWER_ROLES


# ── Opaque Token, Cookie & CSRF Helpers ─────────────────────────────
def hash_opaque_token(raw: str) -> str:
    return hashlib.sha256((raw or "").encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def get_client_ip(request: Optional[Request]) -> str:
    if request is None:
        return "127.0.0.1"
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip() or "127.0.0.1"
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def set_auth_cookies(response: Response, refresh_token: str, csrf_token: str) -> None:
    """Attach httpOnly rotating refresh cookie + readable double-submit CSRF cookie."""
    settings = get_settings()
    secure = settings.get_cookie_secure()
    samesite = settings.get_cookie_samesite()
    max_age = max(60, int(settings.refresh_token_expiry_seconds))

    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        secure=secure,
        samesite=samesite,
        path="/api/auth",
        max_age=max_age,
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        secure=secure,
        samesite=samesite,
        path="/",
        max_age=max_age,
    )


def clear_auth_cookies(response: Response) -> None:
    settings = get_settings()
    secure = settings.get_cookie_secure()
    samesite = settings.get_cookie_samesite()
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path="/api/auth",
        secure=secure,
        httponly=True,
        samesite=samesite,
    )
    response.delete_cookie(
        key=CSRF_COOKIE_NAME,
        path="/",
        secure=secure,
        httponly=False,
        samesite=samesite,
    )


def verify_csrf_double_submit(request: Request) -> None:
    """Enforce double-submit CSRF cookie vs `X-CSRF-Token` header via constant-time match."""
    cookie_token = (request.cookies.get(CSRF_COOKIE_NAME) or "").strip()
    header_token = (request.headers.get(CSRF_HEADER_NAME) or "").strip()
    if not cookie_token or not header_token or not hmac.compare_digest(cookie_token, header_token):
        raise HTTPException(
            status_code=403,
            detail="CSRF validation failed: missing or mismatched X-CSRF-Token header.",
        )


# ── Asymmetric JWT Token Issuance & Strict Verification ─────────────
def create_access_token(
    customer_id: str,
    email: str,
    name: str,
    expires_delta_seconds: Optional[int] = None,
    role: str = "claimant",
    org_id: str = DEFAULT_ORG_ID,
) -> str:
    """Create a short-lived asymmetric JWT (`EdDSA`/`RS256` with `kid` and `jti`)."""
    settings = get_settings()
    now = int(time.time())
    expiry = (
        now + expires_delta_seconds
        if expires_delta_seconds is not None
        else now + int(settings.jwt_expiry_seconds)
    )
    resolved_role = normalize_role(role, strict=True)
    resolved_org_id = str(org_id or DEFAULT_ORG_ID).strip() or DEFAULT_ORG_ID

    payload = {
        "sub": customer_id,
        "email": email,
        "name": name,
        "role": resolved_role,
        "org_id": resolved_org_id,
        "jti": uuid4().hex,
        "iat": now,
        "exp": expiry,
    }
    return get_jwt_key_manager().sign_jwt(payload, typ="JWT")


def decode_access_token(token: str) -> Dict[str, Any]:
    """
    Verify and decode an asymmetric JWT strictly (`EdDSA` / `RS256` only, valid `kid`).
    Rejects `HS256`, `none`, expired tokens, future `iat`, and `media_ticket` tokens.
    """
    payload = get_jwt_key_manager().verify_jwt(token, expected_typ="JWT")

    customer_id = payload.get("sub")
    if not customer_id or not isinstance(customer_id, str):
        raise HTTPException(
            status_code=401,
            detail="Token missing valid subject (customer_id).",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if payload.get("type") == "media_ticket":
        raise HTTPException(
            status_code=401,
            detail="Media access tickets cannot be used as API access tokens.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    now = int(time.time())
    exp = payload.get("exp")
    if not exp or not isinstance(exp, (int, float)) or exp < now:
        raise HTTPException(
            status_code=401,
            detail="Authentication token has expired. Please sign in again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    iat = payload.get("iat")
    if iat and isinstance(iat, (int, float)) and iat > (now + 120):
        raise HTTPException(
            status_code=401,
            detail="Token issued in the future. Please check system clock.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return payload


# ── Ephemeral Asymmetric Media Access Tickets ───────────────────────
def create_media_ticket(customer_id: str, claim_id: str, expires_in: int = 60) -> str:
    """Generate a short-lived (<=60s) asymmetric-signed media ticket scoped to a single claim."""
    now = int(time.time())
    ttl = min(int(expires_in), 60)
    payload = {
        "sub": customer_id,
        "claim_id": claim_id,
        "type": "media_ticket",
        "jti": uuid4().hex,
        "iat": now,
        "exp": now + ttl,
    }
    return get_jwt_key_manager().sign_jwt(payload, typ="MEDIA_TICKET")


def verify_media_ticket(ticket: str, claim_id: str) -> Dict[str, Any]:
    """Verify an ephemeral asymmetric-signed media ticket."""
    payload = get_jwt_key_manager().verify_jwt(ticket, expected_typ="MEDIA_TICKET")

    if payload.get("type") != "media_ticket":
        raise HTTPException(status_code=401, detail="Provided token is not a media access ticket.")

    now = int(time.time())
    exp = payload.get("exp", 0)
    if not isinstance(exp, (int, float)) or exp < now:
        raise HTTPException(status_code=401, detail="Media access ticket has expired.")

    ticket_claim = payload.get("claim_id")
    if not ticket_claim or ticket_claim != claim_id:
        raise HTTPException(
            status_code=403,
            detail="Media ticket is not authorized for this claim.",
        )

    return payload


# ── DB-Persisted Rotating Refresh Token Families ────────────────────
async def issue_refresh_token(
    *,
    user_id: str,
    organisation_id: str,
    role: str,
    ip: str = "127.0.0.1",
    user_agent: str = "",
    family_id: Optional[str] = None,
    parent_token_id: Optional[str] = None,
) -> Tuple[str, str]:
    """Persist a SHA-256 hashed 32-byte CSPRNG refresh token into `auth_refresh_tokens`."""
    from .database import get_db_tx

    settings = get_settings()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_opaque_token(raw_token)
    token_id = f"RTK-{uuid4().hex}"
    resolved_family = family_id or f"FAM-{uuid4().hex}"
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(60, int(settings.refresh_token_expiry_seconds)))

    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO auth_refresh_tokens
                (token_id, family_id, user_id, organisation_id, role, token_hash,
                 parent_token_id, expires_at, created_ip, user_agent)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            """,
            token_id,
            resolved_family,
            user_id,
            organisation_id,
            normalize_role(role),
            token_hash,
            parent_token_id,
            expires_at,
            (ip or "127.0.0.1")[:64],
            (user_agent or "")[:256],
        )
    return raw_token, resolved_family


async def rotate_refresh_token(
    raw_token: str,
    *,
    ip: str = "127.0.0.1",
    user_agent: str = "",
) -> Dict[str, Any]:
    """
    Rotate a refresh token atomically with reuse detection.
    Reusing any previously rotated or revoked token revokes the ENTIRE `family_id`!
    """
    from .database import get_db_tx, log_audit_event

    if not raw_token or not raw_token.strip():
        raise HTTPException(status_code=401, detail="Missing refresh token.")

    token_hash = hash_opaque_token(raw_token.strip())
    reuse_event: Optional[Tuple[str, str, str]] = None

    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            """
            SELECT token_id, family_id, user_id, organisation_id, role,
                   expires_at, rotated_at, revoked_at
            FROM auth_refresh_tokens
            WHERE token_hash = $1
            FOR UPDATE
            """,
            token_hash,
        )
        if not row:
            raise HTTPException(status_code=401, detail="Invalid refresh token.")

        now_utc = datetime.now(timezone.utc)
        if row["rotated_at"] is not None or row["revoked_at"] is not None:
            await conn.execute(
                """
                UPDATE auth_refresh_tokens
                SET revoked_at = $2, revoke_reason = 'refresh_token_reuse_detected'
                WHERE family_id = $1 AND revoked_at IS NULL
                """,
                row["family_id"],
                now_utc,
            )
            reuse_event = (row["user_id"], row["organisation_id"], row["family_id"])
        else:
            if row["expires_at"] <= now_utc:
                await conn.execute(
                    """
                    UPDATE auth_refresh_tokens
                    SET revoked_at = $2, revoke_reason = 'expired'
                    WHERE token_id = $1
                    """,
                    row["token_id"],
                    now_utc,
                )
                raise HTTPException(status_code=401, detail="Refresh token has expired.")

            settings = get_settings()
            new_raw = secrets.token_urlsafe(32)
            new_hash = hash_opaque_token(new_raw)
            new_id = f"RTK-{uuid4().hex}"
            new_exp = now_utc + timedelta(seconds=max(60, int(settings.refresh_token_expiry_seconds)))

            await conn.execute(
                """
                UPDATE auth_refresh_tokens
                SET rotated_at = $2, replaced_by_token_id = $3
                WHERE token_id = $1
                """,
                row["token_id"],
                now_utc,
                new_id,
            )
            await conn.execute(
                """
                INSERT INTO auth_refresh_tokens
                    (token_id, family_id, user_id, organisation_id, role, token_hash,
                     parent_token_id, expires_at, created_ip, user_agent)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                """,
                new_id,
                row["family_id"],
                row["user_id"],
                row["organisation_id"],
                row["role"],
                new_hash,
                row["token_id"],
                new_exp,
                (ip or "127.0.0.1")[:64],
                (user_agent or "")[:256],
            )
            return {
                "raw_refresh_token": new_raw,
                "family_id": row["family_id"],
                "user_id": row["user_id"],
                "organisation_id": row["organisation_id"],
                "role": row["role"],
            }

    if reuse_event is not None:
        uid, oid, fam_id = reuse_event
        await log_audit_event(
            user_id=uid,
            organisation_id=oid,
            action="REFRESH_TOKEN_REUSE_DETECTED",
            details=f"Refresh token reuse detected for family {fam_id}; entire token family revoked.",
            outcome="DENIED",
        )
        raise HTTPException(
            status_code=401,
            detail="Refresh token reuse detected. Session family revoked.",
        )

    raise HTTPException(status_code=401, detail="Invalid refresh token.")


async def revoke_refresh_token_family_by_raw_token(
    raw_token: Optional[str],
    *,
    reason: str = "user_logout",
) -> Optional[str]:
    """Revoke the entire refresh token family matching `raw_token`, returning `user_id` if found."""
    from .database import get_db_tx

    if not raw_token or not raw_token.strip():
        return None
    token_hash = hash_opaque_token(raw_token.strip())
    now_utc = datetime.now(timezone.utc)
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            "SELECT family_id, user_id FROM auth_refresh_tokens WHERE token_hash = $1",
            token_hash,
        )
        if not row:
            return None
        await conn.execute(
            """
            UPDATE auth_refresh_tokens
            SET revoked_at = $2, revoke_reason = $3
            WHERE family_id = $1 AND revoked_at IS NULL
            """,
            row["family_id"],
            now_utc,
            reason,
        )
        return str(row["user_id"])


# ── DB-Persisted Salted HMAC-SHA256 OTP Challenges ──────────────────
def _hash_otp_code(code: str, salt: str) -> str:
    pepper = get_settings().get_jwt_secret().encode("utf-8")
    return hmac.new(pepper, f"{salt}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


def _is_test_otp_bypass_enabled() -> bool:
    settings = get_settings()
    return (settings.app_env or "").strip().lower() == "test" and bool(settings.allow_test_otp_bypass)


def _sync_pg_dsn() -> str:
    from .database import get_database_url

    return get_database_url()


async def generate_otp_async(identifier: str, ip: str = "127.0.0.1") -> str:
    """Generate a CSPRNG 6-digit OTP and persist ONLY its salted HMAC-SHA256 digest in PostgreSQL."""
    from .database import get_db_tx

    settings = get_settings()
    clean_id = (identifier or "").strip().lower()
    otp = f"{secrets.randbelow(900_000) + 100_000}"
    salt = secrets.token_hex(16)
    otp_hash = _hash_otp_code(otp, salt)
    challenge_id = f"OTP-{uuid4().hex}"
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(settings.otp_expiry_seconds))

    async with get_db_tx() as conn:
        # Invalidate any prior unconsumed challenge for this identifier
        await conn.execute(
            """
            UPDATE otp_challenges
            SET locked_at = NOW()
            WHERE identifier_key = $1 AND consumed_at IS NULL AND locked_at IS NULL
            """,
            clean_id,
        )
        await conn.execute(
            """
            INSERT INTO otp_challenges
                (challenge_id, identifier_key, otp_hash, salt, attempts, max_attempts, expires_at, created_ip)
            VALUES ($1, $2, $3, $4, 0, $5, $6, $7)
            """,
            challenge_id,
            clean_id,
            otp_hash,
            salt,
            int(settings.otp_max_attempts),
            expires_at,
            (ip or "127.0.0.1")[:64],
        )
    return otp


async def verify_otp_async(identifier: str, otp_code: str) -> bool:
    """Verify OTP against PostgreSQL `otp_challenges` with TTL, 3-attempt lockout & single-use guarantee."""
    from .database import get_db_tx

    clean_id = (identifier or "").strip().lower()
    clean_code = (otp_code or "").strip()
    if not clean_id or not clean_code:
        return False

    now_utc = datetime.now(timezone.utc)
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            """
            SELECT challenge_id, otp_hash, salt, attempts, max_attempts,
                   expires_at, consumed_at, locked_at
            FROM otp_challenges
            WHERE identifier_key = $1
            ORDER BY created_at DESC
            LIMIT 1
            FOR UPDATE
            """,
            clean_id,
        )
        if not row:
            return _is_test_otp_bypass_enabled() and clean_code == "123456"

        if row["consumed_at"] is not None or row["locked_at"] is not None:
            return False
        if row["expires_at"] <= now_utc:
            await conn.execute(
                "UPDATE otp_challenges SET locked_at = $2 WHERE challenge_id = $1",
                row["challenge_id"],
                now_utc,
            )
            return False
        if int(row["attempts"]) >= int(row["max_attempts"]):
            await conn.execute(
                "UPDATE otp_challenges SET locked_at = $2 WHERE challenge_id = $1",
                row["challenge_id"],
                now_utc,
            )
            return False

        new_attempts = int(row["attempts"]) + 1
        expected_hash = _hash_otp_code(clean_code, row["salt"])
        is_match = hmac.compare_digest(str(row["otp_hash"]), expected_hash) or (
            _is_test_otp_bypass_enabled() and clean_code == "123456"
        )
        if is_match:
            await conn.execute(
                """
                UPDATE otp_challenges
                SET attempts = $2, consumed_at = $3
                WHERE challenge_id = $1
                """,
                row["challenge_id"],
                new_attempts,
                now_utc,
            )
            return True

        lock_ts = now_utc if new_attempts >= int(row["max_attempts"]) else None
        await conn.execute(
            """
            UPDATE otp_challenges
            SET attempts = $2, locked_at = COALESCE($3, locked_at)
            WHERE challenge_id = $1
            """,
            row["challenge_id"],
            new_attempts,
            lock_ts,
        )
        return False


def generate_otp(identifier: str, ip: str = "127.0.0.1") -> str:
    """Synchronous DB-backed OTP generator (shares `otp_challenges` table with async routes)."""
    settings = get_settings()
    clean_id = (identifier or "").strip().lower()
    otp = f"{secrets.randbelow(900_000) + 100_000}"
    salt = secrets.token_hex(16)
    otp_hash = _hash_otp_code(otp, salt)
    challenge_id = f"OTP-{uuid4().hex}"
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(settings.otp_expiry_seconds))

    with psycopg.connect(_sync_pg_dsn(), autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE otp_challenges
                SET locked_at = NOW()
                WHERE identifier_key = %s AND consumed_at IS NULL AND locked_at IS NULL
                """,
                (clean_id,),
            )
            cur.execute(
                """
                INSERT INTO otp_challenges
                    (challenge_id, identifier_key, otp_hash, salt, attempts, max_attempts, expires_at, created_ip)
                VALUES (%s, %s, %s, %s, 0, %s, %s, %s)
                """,
                (challenge_id, clean_id, otp_hash, salt, int(settings.otp_max_attempts), expires_at, (ip or "127.0.0.1")[:64]),
            )
        conn.commit()
    return otp


def verify_otp(identifier: str, otp_code: str) -> bool:
    """Synchronous DB-backed OTP verifier (shares `otp_challenges` table with async routes)."""
    clean_id = (identifier or "").strip().lower()
    clean_code = (otp_code or "").strip()
    if not clean_id or not clean_code:
        return False

    now_utc = datetime.now(timezone.utc)
    with psycopg.connect(_sync_pg_dsn(), autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT challenge_id, otp_hash, salt, attempts, max_attempts,
                       expires_at, consumed_at, locked_at
                FROM otp_challenges
                WHERE identifier_key = %s
                ORDER BY created_at DESC
                LIMIT 1
                FOR UPDATE
                """,
                (clean_id,),
            )
            row = cur.fetchone()
            if not row:
                conn.commit()
                return _is_test_otp_bypass_enabled() and clean_code == "123456"

            challenge_id, stored_hash, salt, attempts, max_attempts, expires_at, consumed_at, locked_at = row
            if consumed_at is not None or locked_at is not None:
                conn.commit()
                return False
            if expires_at <= now_utc or int(attempts) >= int(max_attempts):
                cur.execute(
                    "UPDATE otp_challenges SET locked_at = %s WHERE challenge_id = %s",
                    (now_utc, challenge_id),
                )
                conn.commit()
                return False

            new_attempts = int(attempts) + 1
            expected_hash = _hash_otp_code(clean_code, salt)
            is_match = hmac.compare_digest(str(stored_hash), expected_hash) or (
                _is_test_otp_bypass_enabled() and clean_code == "123456"
            )
            if is_match:
                cur.execute(
                    "UPDATE otp_challenges SET attempts = %s, consumed_at = %s WHERE challenge_id = %s",
                    (new_attempts, now_utc, challenge_id),
                )
                conn.commit()
                return True

            lock_ts = now_utc if new_attempts >= int(max_attempts) else None
            cur.execute(
                "UPDATE otp_challenges SET attempts = %s, locked_at = COALESCE(%s, locked_at) WHERE challenge_id = %s",
                (new_attempts, lock_ts, challenge_id),
            )
            conn.commit()
            return False


# ── DB-Persisted Sliding-Window Rate Limiter ────────────────────────
async def enforce_sliding_rate_limit(
    bucket_key: str,
    *,
    max_requests: int,
    window_seconds: int,
    detail: str = "Rate limit exceeded. Please try again shortly.",
) -> None:
    """Enforce a PostgreSQL-backed sliding-window rate limit across API workers."""
    from .database import get_db_tx

    now_utc = datetime.now(timezone.utc)
    cutoff = now_utc - timedelta(seconds=max(1, int(window_seconds)))
    key = bucket_key[:160]

    async with get_db_tx() as conn:
        await conn.execute(
            "DELETE FROM auth_rate_limit_events WHERE bucket_key = $1 AND created_at < $2",
            key,
            cutoff,
        )
        cnt = await conn.fetchval(
            "SELECT COUNT(*) FROM auth_rate_limit_events WHERE bucket_key = $1 AND created_at >= $2",
            key,
            cutoff,
        )
        if int(cnt or 0) >= int(max_requests):
            raise HTTPException(
                status_code=429,
                detail=detail,
                headers={"Retry-After": str(max(1, int(window_seconds)))},
            )
        await conn.execute(
            "INSERT INTO auth_rate_limit_events (bucket_key, created_at) VALUES ($1, $2)",
            key,
            now_utc,
        )


async def check_login_rate_limit_async(identifier: str, ip: str = "127.0.0.1") -> None:
    from .database import get_db_tx

    settings = get_settings()
    window = int(settings.auth_rate_limit_window_seconds)
    max_attempts = int(settings.auth_rate_limit_max_attempts)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=window)
    key = f"login_fail:{(identifier or '').strip().lower()}:{ip}"[:160]

    async with get_db_tx() as conn:
        await conn.execute(
            "DELETE FROM auth_rate_limit_events WHERE bucket_key = $1 AND created_at < $2",
            key,
            cutoff,
        )
        cnt = await conn.fetchval(
            "SELECT COUNT(*) FROM auth_rate_limit_events WHERE bucket_key = $1 AND created_at >= $2",
            key,
            cutoff,
        )
    if int(cnt or 0) >= max_attempts:
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed login attempts. Please wait {window} seconds before trying again.",
            headers={"Retry-After": str(window)},
        )


async def record_login_failure_async(identifier: str, ip: str = "127.0.0.1") -> None:
    from .database import get_db_tx

    key = f"login_fail:{(identifier or '').strip().lower()}:{ip}"[:160]
    async with get_db_tx() as conn:
        await conn.execute(
            "INSERT INTO auth_rate_limit_events (bucket_key, created_at) VALUES ($1, $2)",
            key,
            datetime.now(timezone.utc),
        )


async def reset_login_attempts_async(identifier: str, ip: str = "127.0.0.1") -> None:
    from .database import get_db_tx

    key = f"login_fail:{(identifier or '').strip().lower()}:{ip}"[:160]
    async with get_db_tx() as conn:
        await conn.execute("DELETE FROM auth_rate_limit_events WHERE bucket_key = $1", key)


def check_login_rate_limit(identifier: str, ip: str = "127.0.0.1") -> None:
    settings = get_settings()
    window = int(settings.auth_rate_limit_window_seconds)
    max_attempts = int(settings.auth_rate_limit_max_attempts)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=window)
    key = f"login_fail:{(identifier or '').strip().lower()}:{ip}"[:160]
    with psycopg.connect(_sync_pg_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM auth_rate_limit_events WHERE bucket_key = %s AND created_at < %s", (key, cutoff))
            cur.execute(
                "SELECT COUNT(*) FROM auth_rate_limit_events WHERE bucket_key = %s AND created_at >= %s",
                (key, cutoff),
            )
            cnt = int(cur.fetchone()[0] or 0)
    if cnt >= max_attempts:
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed login attempts. Please wait {window} seconds before trying again.",
            headers={"Retry-After": str(window)},
        )


def record_login_failure(identifier: str, ip: str = "127.0.0.1") -> None:
    key = f"login_fail:{(identifier or '').strip().lower()}:{ip}"[:160]
    with psycopg.connect(_sync_pg_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO auth_rate_limit_events (bucket_key, created_at) VALUES (%s, %s)",
                (key, datetime.now(timezone.utc)),
            )


def reset_login_attempts(identifier: str, ip: str = "127.0.0.1") -> None:
    key = f"login_fail:{(identifier or '').strip().lower()}:{ip}"[:160]
    with psycopg.connect(_sync_pg_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM auth_rate_limit_events WHERE bucket_key = %s", (key,))


# ── Dependency: Bearer-Only Authenticated Context (`?token=` Retired) ──
def extract_token_from_request(
    authorization: Optional[str] = Header(None),
) -> Optional[str]:
    """Extract raw JWT token ONLY from Authorization: Bearer header (`?token=` retired in S2.9)."""
    if authorization and authorization.strip().lower().startswith("bearer "):
        return authorization.strip()[7:].strip()
    return None


async def get_current_user(
    authorization: Optional[str] = Header(None),
) -> Dict[str, Any]:
    """Mandatory authentication dependency requiring a valid asymmetric Bearer JWT."""
    raw_token = extract_token_from_request(authorization)
    if not raw_token:
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Please sign in.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_access_token(raw_token)


async def get_optional_user(
    authorization: Optional[str] = Header(None),
) -> Optional[Dict[str, Any]]:
    """Optional authentication dependency. Invalid tokens return HTTP 401."""
    raw_token = extract_token_from_request(authorization)
    if not raw_token:
        return None
    return decode_access_token(raw_token)


async def get_optional_current_user_id(
    authorization: Optional[str] = Header(None),
) -> str:
    """Legacy helper: strictly validates Bearer JWT if provided."""
    settings = get_settings()
    is_prod = (settings.app_env or "").lower() == "production"

    raw_token = extract_token_from_request(authorization)
    if raw_token:
        payload = decode_access_token(raw_token)
        return payload.get("sub", "USR-100001")

    if is_prod:
        raise HTTPException(
            status_code=401,
            detail="Authentication required in production.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return "USR-100001"
