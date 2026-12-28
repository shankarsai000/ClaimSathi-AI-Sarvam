"""PostgreSQL-Only Persistence Layer for ClaimSathi AI (Stage 2 S2.1 / G-07).

Uses `asyncpg` connection pooling, per-transaction RLS session context
(`get_db_tx`), and Alembic (`backend/alembic/`) as the single schema migration
chain. All legacy local-file DB code paths have been retired.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional
from uuid import uuid4

import asyncpg

from .auth import DEFAULT_ORG_ID, hash_password, normalize_role
from .config import Settings, get_settings
from .models import (
    ClaimRecord,
    ClaimStatus,
    DuplicateStatus,
    EvidenceAssetRecord,
    EvidenceCheckRecord,
    MotorAdjusterPlaceholders,
    MotorClaimFormDetails,
    UserConsentInput,
    UserProfile,
    mask_pii_value,
)

BASE_DIR = Path(__file__).resolve().parent.parent.parent
BACKEND_DIR = Path(__file__).resolve().parent.parent

_POOL: Optional[asyncpg.Pool] = None
_POOL_LOOP: Optional[asyncio.AbstractEventLoop] = None
_POOL_DSN: Optional[str] = None

_ALLOWED_CLAIM_UPDATE_COLS = frozenset(
    {
        "policy_reference",
        "claimed_registration",
        "insurer_name",
        "policy_type",
        "incident_location",
        "incident_date",
        "vehicle_type",
        "vehicle_make_model",
        "damage_description",
        "people_involved",
        "injuries_reported",
        "detailed_statement",
        "transcript",
        "customer_confirmation",
        "report_status",
        "insurer_submission_status",
        "motor_claim_form_json",
        "adjuster_assessment_json",
        "updated_at",
    }
)


def get_database_url() -> str:
    """Resolve and validate the PostgreSQL DSN from environment or Settings."""
    env_url = (os.environ.get("DATABASE_URL") or "").strip()
    if env_url:
        Settings.validate_postgres_database_url(env_url)
        return Settings.normalize_asyncpg_dsn(env_url)
    return get_settings().get_asyncpg_dsn()


async def open_db_pool() -> asyncpg.Pool:
    """Create (or reuse on the same loop) the application asyncpg connection pool."""
    global _POOL, _POOL_LOOP, _POOL_DSN
    loop = asyncio.get_running_loop()
    dsn = get_database_url()
    if _POOL is not None and _POOL_LOOP is loop and not loop.is_closed() and _POOL_DSN == dsn:
        return _POOL
    if _POOL is not None and _POOL_LOOP is loop and not loop.is_closed():
        await _POOL.close()
    settings = get_settings()
    _POOL = await asyncpg.create_pool(
        dsn=dsn,
        min_size=max(1, settings.db_pool_min_size),
        max_size=max(2, settings.db_pool_max_size),
        server_settings={"timezone": settings.db_timezone or "UTC"},
    )
    _POOL_LOOP = loop
    _POOL_DSN = dsn
    return _POOL


async def close_db_pool() -> None:
    """Gracefully close the active asyncpg pool if bound to the current loop."""
    global _POOL, _POOL_LOOP, _POOL_DSN
    loop = asyncio.get_running_loop()
    if _POOL is not None and _POOL_LOOP is loop:
        await _POOL.close()
    _POOL = None
    _POOL_LOOP = None
    _POOL_DSN = None


async def _apply_tx_security_context(
    conn: asyncpg.Connection,
    customer_id: Optional[str],
    org_id: Optional[str],
    role: Optional[str],
    enforce_app_role: bool,
) -> None:
    """Apply transaction-local GUCs and optional least-privilege role switch."""
    if enforce_app_role:
        await conn.execute("SET LOCAL ROLE claimsathi_app")
    if customer_id is not None or enforce_app_role:
        await conn.execute(
            "SELECT set_config('app.current_customer_id', $1, true)",
            customer_id or "",
        )
    if org_id is not None or enforce_app_role:
        await conn.execute(
            "SELECT set_config('app.current_org_id', $1, true)",
            org_id or "",
        )
    if role is not None or enforce_app_role:
        await conn.execute(
            "SELECT set_config('app.current_role', $1, true)",
            (role or "anonymous").strip().lower(),
        )


@asynccontextmanager
async def get_db_tx(
    customer_id: Optional[str] = None,
    org_id: Optional[str] = None,
    role: Optional[str] = None,
    enforce_app_role: bool = False,
) -> AsyncIterator[asyncpg.Connection]:
    """Yield an asyncpg connection inside an explicit transaction with UTC & RLS GUCs."""
    loop = asyncio.get_running_loop()
    dsn = get_database_url()
    use_pool = (
        _POOL is not None
        and _POOL_LOOP is loop
        and not loop.is_closed()
        and _POOL_DSN == dsn
    )
    if use_pool:
        assert _POOL is not None
        async with _POOL.acquire() as conn:
            async with conn.transaction():
                await _apply_tx_security_context(
                    conn,
                    customer_id=customer_id,
                    org_id=org_id,
                    role=role,
                    enforce_app_role=enforce_app_role,
                )
                yield conn
    else:
        settings = get_settings()
        conn = await asyncpg.connect(
            dsn=dsn,
            timeout=120.0,
            server_settings={"timezone": settings.db_timezone or "UTC"},
        )
        try:
            async with conn.transaction():
                await _apply_tx_security_context(
                    conn,
                    customer_id=customer_id,
                    org_id=org_id,
                    role=role,
                    enforce_app_role=enforce_app_role,
                )
                yield conn
        finally:
            await conn.close()


@asynccontextmanager
async def get_db_conn() -> AsyncIterator[asyncpg.Connection]:
    """Yield a pooled (or short-lived) UTC connection without wrapping single statements in BEGIN/COMMIT."""
    loop = asyncio.get_running_loop()
    dsn = get_database_url()
    use_pool = (
        _POOL is not None
        and _POOL_LOOP is loop
        and not loop.is_closed()
        and _POOL_DSN == dsn
    )
    if use_pool:
        assert _POOL is not None
        async with _POOL.acquire() as conn:
            yield conn
    else:
        settings = get_settings()
        conn = await asyncpg.connect(
            dsn=dsn,
            timeout=120.0,
            server_settings={"timezone": settings.db_timezone or "UTC"},
        )
        try:
            yield conn
        finally:
            await conn.close()


def _run_alembic_upgrade_sync() -> None:
    from alembic import command
    from alembic.config import Config

    ini_path = BACKEND_DIR / "alembic.ini"
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    command.upgrade(cfg, "head")


async def get_alembic_revision_history() -> List[str]:
    """Return applied Alembic revision IDs from alembic_version."""
    async with get_db_tx() as conn:
        exists = await conn.fetchval("SELECT to_regclass('public.alembic_version')")
        if not exists:
            return []
        rows = await conn.fetch("SELECT version_num FROM alembic_version")
        return [str(r["version_num"]) for r in rows]


async def verify_postgres_foreign_keys() -> Dict[str, Any]:
    """Verify PostgreSQL foreign-key constraint definitions and validation status."""
    async with get_db_tx() as conn:
        rows = await conn.fetch(
            """
            SELECT conname, conrelid::regclass::text AS table_name, convalidated
            FROM pg_constraint
            WHERE contype = 'f'
              AND connamespace = 'public'::regnamespace
            ORDER BY table_name, conname
            """
        )
        invalid = [dict(r) for r in rows if not r["convalidated"]]
        return {
            "total_foreign_keys": len(rows),
            "invalid_constraints": invalid,
        }


async def delete_claim_record(claim_id: str) -> bool:
    """Delete a claim and all child rows transactionally while preserving audit_logs."""
    async with get_db_tx() as conn:
        exists = await conn.fetchval("SELECT id FROM claims WHERE id = $1", claim_id)
        if not exists:
            return False

        ev_rows = await conn.fetch(
            "SELECT storage_path, storage_bucket, storage_key FROM evidence_assets WHERE claim_id = $1",
            claim_id,
        )
        rep_rows = await conn.fetch(
            "SELECT pdf_storage_path, storage_bucket, storage_key FROM reports WHERE claim_id = $1",
            claim_id,
        )
        legacy_local_paths = [
            r["storage_path"]
            for r in ev_rows
            if r["storage_path"] and not str(r["storage_path"]).startswith("s3://")
        ] + [
            r["pdf_storage_path"]
            for r in rep_rows
            if r["pdf_storage_path"] and not str(r["pdf_storage_path"]).startswith("s3://")
        ]
        # WORM originals in S3 are intentionally never deleted; only derived report artifacts may be cleaned up.
        derived_s3_keys = [
            (r["storage_bucket"], r["storage_key"])
            for r in rep_rows
            if r["storage_bucket"] and r["storage_key"]
        ]

        await conn.execute(
            """
            DELETE FROM evidence_checks
            WHERE claim_id = $1
               OR evidence_id IN (SELECT evidence_id FROM evidence_assets WHERE claim_id = $1)
            """,
            claim_id,
        )
        await conn.execute("DELETE FROM evidence_assets WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM claim_fields WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM reports WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM claim_status_events WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM timeline_events WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM insurer_submissions WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM capture_sessions WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM conversations WHERE claim_id = $1", claim_id)
        await conn.execute("DELETE FROM claims WHERE id = $1", claim_id)

    for p in legacy_local_paths:
        try:
            if p and os.path.exists(p):
                os.remove(p)
        except Exception:
            pass

    if derived_s3_keys:
        from .storage import get_storage_service

        storage = get_storage_service()
        for bucket, key in derived_s3_keys:
            try:
                await storage.delete_derived_artifact(bucket, key)
            except Exception:
                pass

    return True


async def init_db() -> None:
    """Ensure Alembic schema head is applied and idempotently seed demo vault accounts/claims."""
    async with get_db_tx() as conn:
        users_tbl = await conn.fetchval("SELECT to_regclass('public.users')")
    if not users_tbl:
        await asyncio.to_thread(_run_alembic_upgrade_sync)

    seed_users = [
        (
            "USR-100001",
            "Rahul Sharma",
            "rahul.sharma@claimsathi.in",
            "+91-9876543210",
            hash_password("Rahul@2026"),
            "Bharat General Insurance",
            "2026-09-01T10:00:00",
        ),
        (
            "USR-100002",
            "Sai Shankar Reddy",
            "saishankar.reddy@claimsathi.in",
            "+91-9848022334",
            hash_password("Shankar@2026"),
            "Royal Sundaram General Insurance",
            "2026-09-10T11:15:00",
        ),
        (
            "USR-100003",
            "Ananya Lakshmi Iyer",
            "ananya.iyer@claimsathi.in",
            "+91-9444155667",
            hash_password("Ananya@2026"),
            "Chola MS General Insurance",
            "2026-09-18T14:30:00",
        ),
        (
            "USR-100004",
            "Vikramaditya Deshmukh",
            "vikram.deshmukh@claimsathi.in",
            "+91-9820177889",
            hash_password("Vikram@2026"),
            "ICICI Lombard Motor Insurance",
            "2026-09-25T09:45:00",
        ),
    ]

    seed_claims = [
        (
            "CS-2026-000085",
            "USR-100001",
            "motor",
            "MOT-2026-KA-44210",
            "Bharat General Insurance",
            "Comprehensive Motor Policy",
            "MG Road, Bengaluru",
            "2026-09-14",
            "car",
            "Rear bumper minor dent and tail-lamp crack at traffic signal.",
            "Policyholder (Rahul Sharma)",
            "No injuries reported",
            "On 14 September 2026, while stationary at the MG Road traffic signal in Bengaluru, the insured vehicle (car, Policy MOT-2026-KA-44210) experienced a minor rear-end impact resulting in a rear bumper dent and right tail-lamp crack.",
            "Meri car MG Road signal pe ruki thi jab peeche se halka touch hua. Rear bumper aur tail light mein crack aaya hai. Policy MOT-2026-KA-44210.",
            ClaimStatus.ARCHIVED.value,
            "2026-09-14T16:20:00",
        ),
        (
            "CS-2026-000092",
            "USR-100002",
            "motor",
            "MOT-2024-TS-98765",
            "Royal Sundaram General Insurance",
            "Comprehensive Motor Policy",
            "Madhapur, Hyderabad",
            "2026-10-04",
            "car",
            "Left front door dent and front bumper scratch from side swipe.",
            "Policyholder (Sai Shankar Reddy)",
            "No injuries reported",
            "On 04 October 2026 near Madhapur, Hyderabad, an auto-rickshaw brushed the left side of the insured car (Policy MOT-2024-TS-98765), causing a dent on the left door and front bumper.",
            "Naa car accident ayyindi Hyderabad Madhapur daggara. Policy MOT-2024-TS-98765. Left door and front bumper damage ayyindi.",
            ClaimStatus.CONFIRMED.value,
            "2026-10-04T18:10:00",
        ),
        (
            "CS-2026-000104",
            "USR-100003",
            "motor",
            "MOT-2026-TN-55120",
            "Chola MS General Insurance",
            "Two-Wheeler Comprehensive Policy",
            "Anna Nagar, Chennai",
            "2026-10-19",
            "bike",
            "Front mudguard bent and right indicator broken after skidding on wet road.",
            "Policyholder (Ananya Lakshmi Iyer)",
            "No injuries reported",
            "On 19 October 2026 at Anna Nagar, Chennai, the insured two-wheeler (Policy MOT-2026-TN-55120) skidded during rain, bending the front mudguard and cracking the right indicator.",
            "En bike Anna Nagar Chennai la rain la skid aagiduchu. Policy MOT-2026-TN-55120. Front mudguard and right indicator damage.",
            ClaimStatus.CONFIRMED.value,
            "2026-10-19T12:40:00",
        ),
        (
            "CS-2026-000118",
            "USR-100004",
            "motor",
            "MOT-2026-MH-33901",
            "ICICI Lombard Motor Insurance",
            "Zero Depreciation Motor Policy",
            "Kothrud, Pune",
            "2026-10-28",
            "car",
            "Front grille cracked and right headlamp assembly damaged in parking lot.",
            "Policyholder (Vikramaditya Deshmukh)",
            "No injuries reported",
            "On 28 October 2026 at Kothrud, Pune, a reversing delivery van impacted the front grille and right headlamp of the insured car (Policy MOT-2026-MH-33901).",
            "Pune Kothrud madhe parking madhe majhya car cha front grille aani right headlight damage zala. Policy MOT-2026-MH-33901.",
            ClaimStatus.CONFIRMED.value,
            "2026-10-28T15:05:00",
        ),
    ]

    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO organisations (id, name, org_type, status, created_at)
            VALUES ($1, $2, 'insurer', 'active', '2026-01-01T00:00:00+00:00')
            ON CONFLICT (id) DO NOTHING
            """,
            DEFAULT_ORG_ID,
            "Bharat General Insurance",
        )
        for cid, uname, uemail, uphone, upw, uinsurer, ucreated in seed_users:
            existing = await conn.fetchval(
                "SELECT customer_id FROM users WHERE customer_id = $1", cid
            )
            if not existing:
                await conn.execute(
                    """
                    INSERT INTO users
                        (customer_id, name, email, phone, password_hash, declared_insurer, created_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (customer_id) DO NOTHING
                    """,
                    cid,
                    uname,
                    uemail,
                    uphone,
                    upw,
                    uinsurer,
                    ucreated,
                )
                cns_id = f"CNS-{cid.replace('USR-', '')}"
                await conn.execute(
                    """
                    INSERT INTO user_consents
                        (consent_id, user_id, organisation_id, data_processing_consent,
                         evidence_screening_consent, retention_policy_acknowledged, consented_at)
                    VALUES ($1, $2, $3, 1, 1, 1, $4)
                    ON CONFLICT (consent_id) DO NOTHING
                    """,
                    cns_id,
                    cid,
                    DEFAULT_ORG_ID,
                    ucreated,
                )
                await conn.execute(
                    """
                    INSERT INTO audit_logs (log_id, user_id, organisation_id, claim_id, action, details, timestamp)
                    VALUES ($1, $2, $3, NULL, $4, $5, $6)
                    ON CONFLICT (log_id) DO NOTHING
                    """,
                    f"AUD-INIT-{cid.replace('USR-', '')}",
                    cid,
                    DEFAULT_ORG_ID,
                    "ACCOUNT_CREATED",
                    f"Customer account {cid} ({uname}) registered in database with privacy & screening consent.",
                    ucreated,
                )
            elif cid == "USR-100001":
                await conn.execute(
                    """
                    UPDATE users
                    SET email = $1, phone = $2, password_hash = $3, declared_insurer = $4
                    WHERE customer_id = 'USR-100001'
                    """,
                    uemail,
                    uphone,
                    upw,
                    uinsurer,
                )
            await conn.execute(
                """
                INSERT INTO memberships (user_id, organisation_id, role, status, created_at)
                VALUES ($1, $2, 'claimant', 'active', $3)
                ON CONFLICT (user_id, organisation_id) DO NOTHING
                """,
                cid,
                DEFAULT_ORG_ID,
                ucreated,
            )

        for (
            cl_id,
            cl_uid,
            cl_type,
            cl_pol,
            cl_ins,
            cl_ptype,
            cl_loc,
            cl_date,
            cl_veh,
            cl_dmg,
            cl_ppl,
            cl_inj,
            cl_stmt,
            cl_tr,
            cl_status,
            cl_time,
        ) in seed_claims:
            existing_cl = await conn.fetchval("SELECT id FROM claims WHERE id = $1", cl_id)
            if not existing_cl:
                await conn.execute(
                    """
                    INSERT INTO claims (
                        id, customer_id, insurance_type, policy_reference, insurer_name, policy_type,
                        incident_location, incident_date, vehicle_type, damage_description,
                        people_involved, injuries_reported, detailed_statement, transcript,
                        status, customer_confirmation, report_status, insurer_submission_status,
                        is_demo, created_at, updated_at
                    ) VALUES (
                        $1, $2, $3, $4, $5, $6,
                        $7, $8, $9, $10,
                        $11, $12, $13, $14,
                        $15, $16, $17, $18,
                        $19, $20, $21
                    )
                    ON CONFLICT (id) DO NOTHING
                    """,
                    cl_id,
                    cl_uid,
                    cl_type,
                    cl_pol,
                    cl_ins,
                    cl_ptype,
                    cl_loc,
                    cl_date,
                    cl_veh,
                    cl_dmg,
                    cl_ppl,
                    cl_inj,
                    cl_stmt,
                    cl_tr,
                    cl_status,
                    1,
                    "generated",
                    "simulated_submitted" if cl_status == ClaimStatus.ARCHIVED.value else "not_submitted",
                    1,
                    cl_time,
                    cl_time,
                )
                await conn.execute(
                    """
                    INSERT INTO timeline_events (claim_id, timestamp, title, description)
                    VALUES ($1, $2, $3, $4), ($1, $2, $5, $6)
                    """,
                    cl_id,
                    cl_time,
                    "Claim Created in Customer Vault",
                    f"Claim dossier {cl_id} initialized for customer {cl_uid}.",
                    "Multilingual Transcript & Fields Verified",
                    "Voice/text intake transcribed and structured fields confirmed by policyholder.",
                )


# ── Organisation & Membership Tenancy Helpers ─────────
async def create_organisation(
    org_id: str,
    name: str,
    org_type: str = "insurer",
    status: str = "active",
) -> Dict[str, Any]:
    """Create or fetch an insurer / partner organisation tenant."""
    now = datetime.now(timezone.utc).isoformat()
    clean_id = org_id.strip()
    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO organisations (id, name, org_type, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (id) DO UPDATE SET
                name = EXCLUDED.name,
                org_type = EXCLUDED.org_type,
                status = EXCLUDED.status,
                updated_at = EXCLUDED.updated_at
            """,
            clean_id,
            name.strip(),
            org_type.strip(),
            status.strip(),
            now,
            now,
        )
        row = await conn.fetchrow("SELECT * FROM organisations WHERE id = $1", clean_id)
        return dict(row) if row else {"id": clean_id, "name": name, "org_type": org_type, "status": status}


async def get_organisation(org_id: str) -> Optional[Dict[str, Any]]:
    async with get_db_tx() as conn:
        row = await conn.fetchrow("SELECT * FROM organisations WHERE id = $1", org_id)
        return dict(row) if row else None


async def upsert_membership(
    user_id: str,
    organisation_id: str = DEFAULT_ORG_ID,
    role: str = "claimant",
    status: str = "active",
) -> Dict[str, Any]:
    """Attach or update a user's canonical RBAC role within an organisation."""
    resolved_role = normalize_role(role, strict=True)
    now = datetime.now(timezone.utc).isoformat()
    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO memberships (user_id, organisation_id, role, status, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (user_id, organisation_id) DO UPDATE SET
                role = EXCLUDED.role,
                status = EXCLUDED.status,
                updated_at = EXCLUDED.updated_at
            """,
            user_id,
            organisation_id,
            resolved_role,
            status,
            now,
            now,
        )
        row = await conn.fetchrow(
            "SELECT * FROM memberships WHERE user_id = $1 AND organisation_id = $2",
            user_id,
            organisation_id,
        )
        return dict(row) if row else {
            "user_id": user_id,
            "organisation_id": organisation_id,
            "role": resolved_role,
            "status": status,
        }


async def get_user_primary_membership(
    user_id: str,
    organisation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Fetch active organisation membership & role for a user."""
    async with get_db_conn() as conn:
        if organisation_id:
            row = await conn.fetchrow(
                """
                SELECT m.user_id, m.organisation_id, m.role, m.status, o.name AS organisation_name
                FROM memberships m
                JOIN organisations o ON o.id = m.organisation_id
                WHERE m.user_id = $1 AND m.organisation_id = $2 AND m.status = 'active'
                LIMIT 1
                """,
                user_id,
                organisation_id,
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT m.user_id, m.organisation_id, m.role, m.status, o.name AS organisation_name
                FROM memberships m
                JOIN organisations o ON o.id = m.organisation_id
                WHERE m.user_id = $1 AND m.status = 'active'
                ORDER BY (m.organisation_id = $2) DESC, m.created_at ASC
                LIMIT 1
                """,
                user_id,
                DEFAULT_ORG_ID,
            )
        if row:
            return dict(row)
    return {
        "user_id": user_id,
        "organisation_id": organisation_id or DEFAULT_ORG_ID,
        "role": "claimant",
        "status": "active",
        "organisation_name": "Bharat General Insurance",
    }


# ── Audit Logging ──────────────────────────────────────
async def log_audit_event(
    user_id: str,
    action: str,
    details: str,
    claim_id: Optional[str] = None,
    ip_address: str = "127.0.0.1",
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    outcome: str = "SUCCESS",
    organisation_id: str = DEFAULT_ORG_ID,
) -> None:
    log_id = f"AUD-{uuid4().hex[:8].upper()}"
    now = datetime.now(timezone.utc).isoformat()
    async with get_db_conn() as conn:
        await conn.execute(
            """
            INSERT INTO audit_logs
                (log_id, user_id, organisation_id, claim_id, action, details, ip_address, resource_type, resource_id, outcome, timestamp)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """,
            log_id,
            user_id,
            organisation_id or DEFAULT_ORG_ID,
            claim_id,
            action,
            details,
            ip_address,
            resource_type or "claim",
            resource_id,
            outcome,
            now,
        )


# ── User & Auth Persistence ────────────────────────────
async def generate_next_customer_id() -> str:
    async with get_db_tx() as conn:
        count = int(await conn.fetchval("SELECT COUNT(*) FROM users"))
        next_num = 100001 + count
        while True:
            cid = f"USR-{next_num}"
            exists = await conn.fetchval("SELECT 1 FROM users WHERE customer_id = $1", cid)
            if not exists:
                return cid
            next_num += 1


async def create_user_account(
    name: str,
    email: str,
    phone: str,
    password: str,
    declared_insurer: str,
    consents: UserConsentInput,
    organisation_id: str = DEFAULT_ORG_ID,
    role: str = "claimant",
) -> Optional[UserProfile]:
    customer_id = await generate_next_customer_id()
    now_str = datetime.now(timezone.utc).isoformat()
    pw_hash = hash_password(password)
    consent_id = f"CNS-{customer_id.replace('USR-', '')}"
    resolved_org = organisation_id or DEFAULT_ORG_ID
    resolved_role = normalize_role(role, strict=True)

    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO users (customer_id, name, email, phone, password_hash, declared_insurer, created_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            customer_id,
            name.strip(),
            email.strip().lower(),
            phone.strip(),
            pw_hash,
            declared_insurer,
            now_str,
        )
        await conn.execute(
            """
            INSERT INTO organisations (id, name, org_type, status, created_at)
            VALUES ($1, $2, 'insurer', 'active', $3)
            ON CONFLICT (id) DO NOTHING
            """,
            resolved_org,
            declared_insurer or "Bharat General Insurance",
            now_str,
        )
        await conn.execute(
            """
            INSERT INTO memberships (user_id, organisation_id, role, status, created_at)
            VALUES ($1, $2, $3, 'active', $4)
            ON CONFLICT (user_id, organisation_id) DO UPDATE SET role = EXCLUDED.role
            """,
            customer_id,
            resolved_org,
            resolved_role,
            now_str,
        )
        await conn.execute(
            """
            INSERT INTO user_consents
                (consent_id, user_id, organisation_id, data_processing_consent, evidence_screening_consent,
                 retention_policy_acknowledged, consented_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            consent_id,
            customer_id,
            resolved_org,
            int(consents.data_processing_consent),
            int(consents.evidence_screening_consent),
            int(consents.retention_policy_acknowledged),
            now_str,
        )

    await log_audit_event(
        user_id=customer_id,
        organisation_id=resolved_org,
        action="USER_REGISTERED",
        details=f"Registered account {name} ({customer_id}) in {resolved_org} with role={resolved_role}.",
    )
    return await get_user_profile(customer_id, org_id=resolved_org)


async def get_user_by_identifier(identifier: str) -> Optional[Dict[str, Any]]:
    clean = identifier.strip()
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            """
            SELECT * FROM users
            WHERE LOWER(email) = LOWER($1) OR phone = $1 OR UPPER(customer_id) = UPPER($1)
            """,
            clean,
        )
        return dict(row) if row else None


async def get_user_profile(
    customer_id: str,
    org_id: Optional[str] = None,
) -> Optional[UserProfile]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                u.customer_id,
                u.name,
                u.email,
                u.phone,
                u.declared_insurer,
                u.created_at,
                c.data_processing_consent,
                c.evidence_screening_consent,
                c.retention_policy_acknowledged,
                (SELECT COUNT(*) FROM claims cl WHERE cl.customer_id = u.customer_id) AS total_claims,
                m.organisation_id AS mem_org_id,
                m.role AS mem_role,
                m.organisation_name AS mem_org_name
            FROM users u
            LEFT JOIN LATERAL (
                SELECT data_processing_consent, evidence_screening_consent, retention_policy_acknowledged
                FROM user_consents uc
                WHERE uc.user_id = u.customer_id
                ORDER BY uc.consented_at DESC
                LIMIT 1
            ) c ON TRUE
            LEFT JOIN LATERAL (
                SELECT mb.organisation_id, mb.role, o.name AS organisation_name
                FROM memberships mb
                JOIN organisations o ON o.id = mb.organisation_id
                WHERE mb.user_id = u.customer_id
                  AND mb.status = 'active'
                  AND ($2::text IS NULL OR mb.organisation_id = $2::text)
                ORDER BY (mb.organisation_id = $3) DESC, mb.created_at ASC
                LIMIT 1
            ) m ON TRUE
            WHERE u.customer_id = $1
            """,
            customer_id,
            org_id,
            DEFAULT_ORG_ID,
        )
    if not row:
        return None

    consents = UserConsentInput(
        data_processing_consent=True if row["data_processing_consent"] is None else bool(row["data_processing_consent"]),
        evidence_screening_consent=True if row["evidence_screening_consent"] is None else bool(row["evidence_screening_consent"]),
        retention_policy_acknowledged=True if row["retention_policy_acknowledged"] is None else bool(row["retention_policy_acknowledged"]),
    )

    return UserProfile(
        customer_id=row["customer_id"],
        name=row["name"],
        email=row["email"],
        phone=row["phone"],
        declared_insurer=row["declared_insurer"],
        role=row["mem_role"] or "claimant",
        org_id=row["mem_org_id"] or org_id or DEFAULT_ORG_ID,
        organisation_name=row["mem_org_name"] or "Bharat General Insurance",
        consents=consents,
        total_claims=int(row["total_claims"] or 0),
        created_at=datetime.fromisoformat(row["created_at"]),
    )


# ── Claim ID Generation & Persistence ──────────────────
async def generate_next_cs_claim_id() -> str:
    """Generate official ClaimSathi ID atomically via PostgreSQL sequence: CS-2026-000124+."""
    async with get_db_conn() as conn:
        for _ in range(5):
            seq_val = int(await conn.fetchval("SELECT nextval('cs_claim_id_seq')"))
            candidate = f"CS-2026-{seq_val:06d}"
            exists = await conn.fetchval("SELECT 1 FROM claims WHERE id = $1", candidate)
            if not exists:
                return candidate
            await conn.execute(
                """
                SELECT setval(
                    'cs_claim_id_seq',
                    GREATEST(
                        (
                            SELECT COALESCE(MAX(
                                CASE
                                    WHEN id ~ '^CS-2026-[0-9]+$' THEN CAST(SPLIT_PART(id, '-', 3) AS INTEGER)
                                    ELSE 0
                                END
                            ), 123)
                            FROM claims
                        ) + 1,
                        $1::bigint + 1
                    ),
                    false
                )
                """,
                seq_val,
            )
        seq_val = int(await conn.fetchval("SELECT nextval('cs_claim_id_seq')"))
        return f"CS-2026-{seq_val:06d}"


def build_detailed_incident_statement(
    incident_date: str,
    incident_location: str,
    vehicle_type: str,
    policy_reference: str,
    damage_description: str,
    people_involved: str = "Policyholder (Driver)",
    injuries_reported: str = "No physical injuries reported",
) -> str:
    """Generate SECTION 04 — Detailed Incident Statement from structured conversation details."""
    return (
        f"On {incident_date}, at or near {incident_location}, the insured motor vehicle "
        f"({vehicle_type.upper()}, covered under Policy Reference {policy_reference}) was involved "
        f"in a reported motor incident. Per the policyholder's chronological voice and text statement, "
        f"the resulting vehicle damage consists of: {damage_description}. "
        f"Persons involved: {people_involved}. Injuries reported: {injuries_reported}. "
        f"This statement was synthesized from the customer's interactive intake conversation and "
        f"verified by the policyholder prior to dossier generation."
    )


async def _count_claim_evidence(conn: asyncpg.Connection, claim_id: str) -> tuple[int, int]:
    img_cnt = int(
        await conn.fetchval(
            "SELECT COUNT(*) FROM evidence_assets WHERE claim_id = $1 AND media_type = 'image'",
            claim_id,
        )
    )
    vid_cnt = int(
        await conn.fetchval(
            "SELECT COUNT(*) FROM evidence_assets WHERE claim_id = $1 AND media_type = 'video'",
            claim_id,
        )
    )
    return img_cnt, vid_cnt


def _compute_masked_pii_summary(form: MotorClaimFormDetails) -> Dict[str, Optional[str]]:
    """Compute DPDP-masked summary for sensitive customer identifiers."""
    return {
        "bank_account_number_masked": mask_pii_value(form.bank_account_number, 4) if form.bank_account_number else None,
        "driver_license_number_masked": mask_pii_value(form.driver_license_number, 4) if form.driver_license_number else None,
        "registered_mobile_masked": mask_pii_value(form.registered_mobile, 4) if form.registered_mobile else None,
    }


def _parse_claim_status_safe(raw_status: Optional[str]) -> ClaimStatus:
    """Normalize canonical or legacy DB claim status strings without raising."""
    from .claims.state_machine import LEGACY_STATUS_MAP

    cleaned = str(raw_status or "").strip().lower()
    mapped = LEGACY_STATUS_MAP.get(cleaned, cleaned)
    try:
        return ClaimStatus(mapped)
    except ValueError:
        return ClaimStatus.INTAKE_CONFIRMED


def _row_to_claim_record(row: asyncpg.Record, img_cnt: int = 0, vid_cnt: int = 0) -> ClaimRecord:
    keys = set(row.keys())
    raw_form = row["motor_claim_form_json"] if "motor_claim_form_json" in keys and row["motor_claim_form_json"] else "{}"
    try:
        parsed_form = json.loads(raw_form) if isinstance(raw_form, str) else (raw_form or {})
        motor_form = MotorClaimFormDetails(**parsed_form) if isinstance(parsed_form, dict) else MotorClaimFormDetails()
    except Exception:
        motor_form = MotorClaimFormDetails()

    raw_adj = row["adjuster_assessment_json"] if "adjuster_assessment_json" in keys and row["adjuster_assessment_json"] else "{}"
    try:
        parsed_adj = json.loads(raw_adj) if isinstance(raw_adj, str) else (raw_adj or {})
        adj_data = MotorAdjusterPlaceholders(**parsed_adj) if isinstance(parsed_adj, dict) else MotorAdjusterPlaceholders()
    except Exception:
        adj_data = MotorAdjusterPlaceholders()

    return ClaimRecord(
        id=row["id"],
        customer_id=row["customer_id"] if "customer_id" in keys and row["customer_id"] else "USR-100001",
        organisation_id=row["organisation_id"] if "organisation_id" in keys and row["organisation_id"] else DEFAULT_ORG_ID,
        insurance_type=row["insurance_type"] if "insurance_type" in keys and row["insurance_type"] else "motor",
        policy_reference=row["policy_reference"],
        claimed_registration=row["claimed_registration"] if "claimed_registration" in keys and row["claimed_registration"] else None,
        insurer_name=row["insurer_name"] if "insurer_name" in keys and row["insurer_name"] else "Bharat General Insurance",
        policy_type=row["policy_type"] if "policy_type" in keys and row["policy_type"] else "Comprehensive Motor Policy",
        incident_location=row["incident_location"],
        incident_date=row["incident_date"],
        vehicle_type=row["vehicle_type"],
        vehicle_make_model=row["vehicle_make_model"] if "vehicle_make_model" in keys and row["vehicle_make_model"] else None,
        damage_description=row["damage_description"],
        people_involved=row["people_involved"] if "people_involved" in keys and row["people_involved"] else "Policyholder (Driver)",
        injuries_reported=row["injuries_reported"] if "injuries_reported" in keys and row["injuries_reported"] else "No physical injuries reported",
        detailed_statement=row["detailed_statement"] if "detailed_statement" in keys and row["detailed_statement"] else "",
        transcript=row["transcript"] or "",
        status=_parse_claim_status_safe(row["status"]),
        customer_confirmation=bool(row["customer_confirmation"]) if "customer_confirmation" in keys else True,
        report_status=row["report_status"] if "report_status" in keys and row["report_status"] else "not_generated",
        insurer_submission_status=row["insurer_submission_status"] if "insurer_submission_status" in keys and row["insurer_submission_status"] else "not_submitted",
        evidence_count_images=img_cnt,
        evidence_count_videos=vid_cnt,
        motor_claim_form=motor_form,
        insurer_adjuster_data=adj_data,
        masked_pii_summary=_compute_masked_pii_summary(motor_form),
        is_demo=bool(row["is_demo"]),
        created_at=datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.fromisoformat(row["updated_at"]),
    )


async def insert_claim(
    claim: ClaimRecord,
    conversation_turns: Optional[list[dict[str, Any]]] = None,
) -> ClaimRecord:
    if not claim.detailed_statement:
        claim.detailed_statement = build_detailed_incident_statement(
            incident_date=claim.incident_date,
            incident_location=claim.incident_location,
            vehicle_type=claim.vehicle_type,
            policy_reference=claim.policy_reference,
            damage_description=claim.damage_description,
            people_involved=claim.people_involved,
            injuries_reported=claim.injuries_reported,
        )

    now = datetime.now(timezone.utc).isoformat()
    motor_form_json = json.dumps(
        claim.motor_claim_form.model_dump() if claim.motor_claim_form else {},
        ensure_ascii=False,
    )
    adj_json = json.dumps(
        claim.insurer_adjuster_data.model_dump() if claim.insurer_adjuster_data else {},
        ensure_ascii=False,
    )
    org_id = claim.organisation_id or DEFAULT_ORG_ID
    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO claims (
                id, customer_id, organisation_id, insurance_type, policy_reference, claimed_registration,
                insurer_name, policy_type, incident_location, incident_date, vehicle_type,
                vehicle_make_model, damage_description, people_involved, injuries_reported,
                detailed_statement, transcript, status, customer_confirmation, report_status,
                insurer_submission_status, motor_claim_form_json, adjuster_assessment_json,
                is_demo, created_at, updated_at
            ) VALUES (
                $1, $2, $3, $4, $5, $6,
                $7, $8, $9, $10, $11,
                $12, $13, $14, $15,
                $16, $17, $18, $19, $20,
                $21, $22, $23,
                $24, $25, $26
            )
            """,
            claim.id,
            claim.customer_id,
            org_id,
            claim.insurance_type,
            claim.policy_reference,
            claim.claimed_registration,
            claim.insurer_name,
            claim.policy_type,
            claim.incident_location,
            claim.incident_date,
            claim.vehicle_type,
            claim.vehicle_make_model,
            claim.damage_description,
            claim.people_involved,
            claim.injuries_reported,
            claim.detailed_statement,
            claim.transcript,
            claim.status.value,
            int(claim.customer_confirmation),
            claim.report_status,
            claim.insurer_submission_status,
            motor_form_json,
            adj_json,
            1,
            claim.created_at.isoformat(),
            claim.updated_at.isoformat(),
        )

        await conn.execute(
            """
            INSERT INTO claim_fields
                (claim_id, organisation_id, field_name, label, value, confidence, is_edited, is_verified, updated_at)
            SELECT $1, $2, f.field_name, f.label, f.value, 'high', 0, 1, $6
            FROM unnest($3::text[], $4::text[], $5::text[]) AS f(field_name, label, value)
            """,
            claim.id,
            org_id,
            ["policy_reference", "incident_location", "incident_date", "vehicle_type", "damage_description"],
            ["Policy Reference", "Incident Location", "Incident Date", "Vehicle Type", "Damage Description"],
            [
                claim.policy_reference,
                claim.incident_location,
                claim.incident_date,
                claim.vehicle_type,
                claim.damage_description,
            ],
            now,
        )

        conv_id = f"CONV-{uuid4().hex[:8].upper()}"
        await conn.execute(
            """
            INSERT INTO conversations
                (conversation_id, claim_id, user_id, organisation_id, language, turns_json, transcript_full, created_at, updated_at)
            VALUES ($1, $2, $3, $4, 'indic-auto', $5, $6, $7, $8)
            """,
            conv_id,
            claim.id,
            claim.customer_id,
            org_id,
            json.dumps(conversation_turns or []),
            claim.transcript,
            now,
            now,
        )

        events = [
            (
                claim.id,
                org_id,
                now,
                "Claim Created [DEMO]",
                f"Claim case {claim.id} created for customer {claim.customer_id}.",
            ),
            (
                claim.id,
                org_id,
                now,
                "Transcript Processed [MOCK]",
                "Multilingual voice/text intake analysed and structured fields extracted.",
            ),
            (
                claim.id,
                org_id,
                now,
                "Fields Confirmed",
                "Customer reviewed and confirmed extracted claim information.",
            ),
        ]
        event_titles = [e[3] for e in events]
        event_descs = [e[4] for e in events]
        await conn.execute(
            """
            INSERT INTO timeline_events (claim_id, organisation_id, timestamp, title, description)
            SELECT $1, $2, $3, ev.title, ev.description
            FROM unnest($4::text[], $5::text[]) AS ev(title, description)
            """,
            claim.id,
            org_id,
            now,
            event_titles,
            event_descs,
        )
        await conn.execute(
            """
            INSERT INTO claim_status_events (claim_id, organisation_id, status, title, description, timestamp)
            SELECT $1, $2, $3, ev.title, ev.description, $4
            FROM unnest($5::text[], $6::text[]) AS ev(title, description)
            """,
            claim.id,
            org_id,
            claim.status.value,
            now,
            event_titles,
            event_descs,
        )

    await log_audit_event(
        user_id=claim.customer_id,
        claim_id=claim.id,
        organisation_id=org_id,
        action="CLAIM_CREATED",
        details=f"Claim {claim.id} created with policy {claim.policy_reference}.",
    )
    return claim


async def add_timeline_event(
    claim_id: str,
    title: str,
    description: str,
    status: str = "confirmed",
    organisation_id: Optional[str] = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    async with get_db_tx() as conn:
        resolved_org = organisation_id
        if not resolved_org:
            resolved_org = (
                await conn.fetchval("SELECT organisation_id FROM claims WHERE id = $1", claim_id)
                or DEFAULT_ORG_ID
            )
        await conn.execute(
            """
            INSERT INTO timeline_events (claim_id, organisation_id, timestamp, title, description)
            VALUES ($1, $2, $3, $4, $5)
            """,
            claim_id,
            resolved_org,
            now,
            title,
            description,
        )
        await conn.execute(
            """
            INSERT INTO claim_status_events (claim_id, organisation_id, status, title, description, timestamp)
            VALUES ($1, $2, $3, $4, $5, $6)
            """,
            claim_id,
            resolved_org,
            status,
            title,
            description,
            now,
        )


async def update_claim_record(
    claim_id: str, updates: Dict[str, Any]
) -> Optional[ClaimRecord]:
    if not updates:
        return await get_claim(claim_id)
    bad_cols = sorted(set(updates.keys()) - _ALLOWED_CLAIM_UPDATE_COLS)
    if bad_cols:
        raise ValueError(f"Unsupported claim update column(s): {bad_cols}")

    updates_copy = dict(updates)
    updates_copy["updated_at"] = datetime.now(timezone.utc).isoformat()
    cols = list(updates_copy.keys())
    assignments = ", ".join(f"{col} = ${idx}" for idx, col in enumerate(cols, start=1))
    values = [updates_copy[col] for col in cols] + [claim_id]
    id_param = f"${len(values)}"

    async with get_db_tx() as conn:
        await conn.execute(f"UPDATE claims SET {assignments} WHERE id = {id_param}", *values)
    return await get_claim(claim_id)


async def get_claim(claim_id: str) -> Optional[ClaimRecord]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                c.*,
                (SELECT COUNT(*) FROM evidence_assets ea WHERE ea.claim_id = c.id AND ea.media_type = 'image') AS _img_cnt,
                (SELECT COUNT(*) FROM evidence_assets ea WHERE ea.claim_id = c.id AND ea.media_type = 'video') AS _vid_cnt
            FROM claims c
            WHERE c.id = $1
            """,
            claim_id,
        )
        if not row:
            return None
        return _row_to_claim_record(row, int(row["_img_cnt"] or 0), int(row["_vid_cnt"] or 0))


async def get_all_claims(
    customer_id: Optional[str] = None,
    org_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    actor_role: Optional[str] = None,
) -> List[ClaimRecord]:
    enforce_rls = bool(org_id or actor_role)
    async with get_db_tx(
        customer_id=actor_id or customer_id,
        org_id=org_id,
        role=actor_role,
        enforce_app_role=enforce_rls,
    ) as conn:
        if customer_id and org_id and actor_role != "platform_admin":
            rows = await conn.fetch(
                "SELECT * FROM claims WHERE customer_id = $1 AND organisation_id = $2 ORDER BY created_at DESC",
                customer_id,
                org_id,
            )
        elif customer_id:
            rows = await conn.fetch(
                "SELECT * FROM claims WHERE customer_id = $1 ORDER BY created_at DESC",
                customer_id,
            )
        elif org_id and actor_role != "platform_admin":
            rows = await conn.fetch(
                "SELECT * FROM claims WHERE organisation_id = $1 ORDER BY created_at DESC",
                org_id,
            )
        else:
            rows = await conn.fetch("SELECT * FROM claims ORDER BY created_at DESC")
        results: List[ClaimRecord] = []
        for row in rows:
            img_cnt, vid_cnt = await _count_claim_evidence(conn, row["id"])
            results.append(_row_to_claim_record(row, img_cnt, vid_cnt))
        return results


async def get_timeline(claim_id: str) -> List[Dict[str, Any]]:
    async with get_db_tx() as conn:
        rows = await conn.fetch(
            "SELECT * FROM timeline_events WHERE claim_id = $1 ORDER BY id ASC",
            claim_id,
        )
        return [
            {
                "timestamp": row["timestamp"],
                "title": row["title"],
                "description": row["description"],
            }
            for row in rows
        ]


# ── Evidence & Cross-Claim Fingerprint Persistence ─────
async def get_all_evidence_fingerprints(organisation_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Retrieve stored SHA-256 and perceptual hashes, scoped strictly to `organisation_id` when supplied."""
    async with get_db_tx() as conn:
        if organisation_id:
            rows = await conn.fetch(
                """
                SELECT c.check_id, c.evidence_id, c.claim_id, c.sha256_hash, c.perceptual_hash,
                       a.user_id, a.organisation_id, a.media_type, a.original_filename
                FROM evidence_checks c
                JOIN evidence_assets a ON c.evidence_id = a.evidence_id
                WHERE a.organisation_id = $1
                ORDER BY c.checked_at ASC
                """,
                organisation_id,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT c.check_id, c.evidence_id, c.claim_id, c.sha256_hash, c.perceptual_hash,
                       a.user_id, a.organisation_id, a.media_type, a.original_filename
                FROM evidence_checks c
                JOIN evidence_assets a ON c.evidence_id = a.evidence_id
                ORDER BY c.checked_at ASC
                """
            )
        return [dict(r) for r in rows]


async def count_claim_media_items(claim_id: str, media_type: str) -> int:
    async with get_db_tx() as conn:
        return int(
            await conn.fetchval(
                "SELECT COUNT(*) FROM evidence_assets WHERE claim_id = $1 AND media_type = $2",
                claim_id,
                media_type,
            )
        )


async def insert_evidence_asset_and_check(
    asset: EvidenceAssetRecord,
    storage_path: str,
    raw_matched_claim_id: Optional[str] = None,
    organisation_id: Optional[str] = None,
    storage_bucket: Optional[str] = None,
    storage_key: Optional[str] = None,
    object_version_id: Optional[str] = None,
    object_lock_mode: Optional[str] = None,
    object_lock_retain_until: Optional[str] = None,
    server_sha256: Optional[str] = None,
) -> None:
    async with get_db_tx() as conn:
        resolved_org = organisation_id
        if not resolved_org:
            resolved_org = (
                await conn.fetchval("SELECT organisation_id FROM claims WHERE id = $1", asset.claim_id)
                or DEFAULT_ORG_ID
            )
        await conn.execute(
            """
            INSERT INTO evidence_assets
                (evidence_id, claim_id, user_id, organisation_id, label, media_type, capture_method,
                 capture_session_id, original_filename, detected_mime, file_size_bytes,
                 storage_path, storage_bucket, storage_key, object_version_id,
                 object_lock_mode, object_lock_retain_until, server_sha256,
                 width, height, exif_metadata_json, upload_timestamp,
                 shot_role, parent_wide_evidence_id, capture_source,
                 captured_at_client, received_at_server, client_sha256,
                 delayed_upload, upload_delay_seconds, client_geo_lat, client_geo_lon,
                 quarantined, quarantine_reason_code, quarantine_storage_key, fast_track_eligible)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22,
                    $23, $24, $25, $26, $27, $28, $29, $30, $31, $32, $33, $34, $35, $36)
            """,
            asset.evidence_id,
            asset.claim_id,
            asset.user_id,
            resolved_org,
            asset.label,
            asset.media_type,
            asset.capture_method,
            asset.capture_session_id,
            asset.original_filename,
            asset.detected_mime,
            asset.file_size_bytes,
            storage_path,
            storage_bucket,
            storage_key,
            object_version_id,
            object_lock_mode,
            object_lock_retain_until,
            server_sha256 or asset.screening.sha256_hash,
            asset.width,
            asset.height,
            json.dumps(asset.exif_metadata),
            asset.upload_timestamp.isoformat(),
            asset.shot_role,
            asset.parent_wide_evidence_id,
            asset.capture_source or "gallery_upload",
            _parse_iso_dt_or_none(asset.captured_at_client),
            _parse_iso_dt_or_none(asset.received_at_server),
            asset.client_sha256,
            bool(asset.delayed_upload),
            asset.upload_delay_seconds,
            asset.client_geo_lat,
            asset.client_geo_lon,
            bool(asset.quarantined),
            asset.quarantine_reason_code,
            asset.quarantine_storage_key,
            bool(asset.fast_track_eligible),
        )
        chk = asset.screening
        await conn.execute(
            """
            INSERT INTO evidence_checks
                (check_id, evidence_id, claim_id, organisation_id, sha256_hash, perceptual_hash,
                 magic_bytes_valid, detected_format, malware_scan_status,
                 c2pa_found, synthid_found, provenance_result, provenance_system_response,
                 provenance_details_json, duplicate_status, duplicate_match_type,
                 matched_claim_id, matched_evidence_id, hamming_distance,
                 requires_human_review, screening_outcome_label, checked_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22)
            """,
            chk.check_id,
            chk.evidence_id,
            chk.claim_id,
            resolved_org,
            chk.sha256_hash,
            chk.perceptual_hash,
            int(chk.magic_bytes_valid),
            chk.detected_format,
            chk.malware_scan_status,
            int(chk.c2pa_found),
            int(chk.synthid_found),
            chk.provenance_result,
            chk.provenance_system_response,
            json.dumps(chk.provenance_details),
            chk.duplicate_status.value,
            chk.duplicate_match_type,
            raw_matched_claim_id,
            chk.matched_evidence_id,
            chk.hamming_distance,
            int(chk.requires_human_review),
            chk.screening_outcome_label,
            chk.checked_at.isoformat(),
        )


async def get_evidence_asset_file_meta(
    claim_id: str, evidence_id: str
) -> Optional[Dict[str, Any]]:
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            """
            SELECT storage_path, storage_bucket, storage_key, object_version_id,
                   object_lock_mode, erasure_status, detected_mime, original_filename
            FROM evidence_assets
            WHERE claim_id = $1 AND evidence_id = $2
            """,
            claim_id,
            evidence_id,
        )
        return dict(row) if row else None


async def get_claim_evidence(
    claim_id: str, requesting_user_id: Optional[str] = None
) -> List[EvidenceAssetRecord]:
    async with get_db_tx() as conn:
        rows = await conn.fetch(
            """
            SELECT a.*, c.check_id, c.sha256_hash, c.perceptual_hash, c.magic_bytes_valid,
                   c.detected_format, c.malware_scan_status, c.c2pa_found, c.synthid_found,
                   c.provenance_result, c.provenance_system_response, c.provenance_details_json,
                   c.duplicate_status, c.duplicate_match_type, c.matched_claim_id,
                   c.matched_evidence_id, c.hamming_distance, c.requires_human_review,
                   c.screening_outcome_label, c.checked_at
            FROM evidence_assets a
            JOIN evidence_checks c ON a.evidence_id = c.evidence_id
            WHERE a.claim_id = $1
            ORDER BY a.upload_timestamp ASC
            """,
            claim_id,
        )
        results: List[EvidenceAssetRecord] = []
        for r in rows:
            matched_cid = r["matched_claim_id"]
            safe_matched_ref = None
            if matched_cid:
                if matched_cid == claim_id:
                    safe_matched_ref = f"Same Claim ({claim_id})"
                else:
                    matched_owner = await conn.fetchval(
                        "SELECT customer_id FROM claims WHERE id = $1", matched_cid
                    )
                    if matched_owner and requesting_user_id and matched_owner == requesting_user_id:
                        safe_matched_ref = f"Previous Claim ({matched_cid})"
                    else:
                        safe_matched_ref = "Protected Cross-Claim Record [REDACTED]"

            chk = EvidenceCheckRecord(
                check_id=r["check_id"],
                evidence_id=r["evidence_id"],
                claim_id=r["claim_id"],
                sha256_hash=r["sha256_hash"],
                perceptual_hash=r["perceptual_hash"],
                magic_bytes_valid=bool(r["magic_bytes_valid"]),
                detected_format=r["detected_format"],
                malware_scan_status=r["malware_scan_status"],
                c2pa_found=bool(r["c2pa_found"]),
                synthid_found=bool(r["synthid_found"]),
                provenance_result=r["provenance_result"],
                provenance_system_response=r["provenance_system_response"],
                provenance_details=json.loads(r["provenance_details_json"] or "{}"),
                duplicate_status=DuplicateStatus(r["duplicate_status"]),
                duplicate_match_type=r["duplicate_match_type"],
                matched_claim_reference=safe_matched_ref,
                matched_evidence_id=r["matched_evidence_id"],
                hamming_distance=r["hamming_distance"],
                requires_human_review=bool(r["requires_human_review"]),
                screening_outcome_label=r["screening_outcome_label"],
                checked_at=datetime.fromisoformat(r["checked_at"]),
            )
            rkeys = set(r.keys())
            cap_client = r["captured_at_client"] if "captured_at_client" in rkeys else None
            rec_server = r["received_at_server"] if "received_at_server" in rkeys else None
            cli_sha = r["client_sha256"] if "client_sha256" in rkeys else None
            results.append(
                EvidenceAssetRecord(
                    evidence_id=r["evidence_id"],
                    claim_id=r["claim_id"],
                    user_id=r["user_id"],
                    label=r["label"],
                    media_type=r["media_type"],
                    capture_method=r["capture_method"],
                    capture_session_id=r["capture_session_id"],
                    original_filename=r["original_filename"],
                    detected_mime=r["detected_mime"],
                    file_size_bytes=r["file_size_bytes"],
                    width=r["width"],
                    height=r["height"],
                    exif_metadata=json.loads(r["exif_metadata_json"] or "{}"),
                    upload_timestamp=datetime.fromisoformat(r["upload_timestamp"]),
                    screening=chk,
                    shot_role=r["shot_role"] if "shot_role" in rkeys else None,
                    parent_wide_evidence_id=r["parent_wide_evidence_id"] if "parent_wide_evidence_id" in rkeys else None,
                    capture_source=(r["capture_source"] if "capture_source" in rkeys and r["capture_source"] else "gallery_upload"),
                    captured_at_client=cap_client.isoformat() if hasattr(cap_client, "isoformat") else (str(cap_client) if cap_client else None),
                    received_at_server=rec_server.isoformat() if hasattr(rec_server, "isoformat") else (str(rec_server) if rec_server else None),
                    client_sha256=cli_sha.strip() if isinstance(cli_sha, str) and cli_sha.strip() else None,
                    delayed_upload=bool(r["delayed_upload"]) if "delayed_upload" in rkeys and r["delayed_upload"] is not None else False,
                    upload_delay_seconds=int(r["upload_delay_seconds"]) if "upload_delay_seconds" in rkeys and r["upload_delay_seconds"] is not None else None,
                    client_geo_lat=float(r["client_geo_lat"]) if "client_geo_lat" in rkeys and r["client_geo_lat"] is not None else None,
                    client_geo_lon=float(r["client_geo_lon"]) if "client_geo_lon" in rkeys and r["client_geo_lon"] is not None else None,
                    quarantined=bool(r["quarantined"]) if "quarantined" in rkeys and r["quarantined"] is not None else False,
                    quarantine_reason_code=r["quarantine_reason_code"] if "quarantine_reason_code" in rkeys else None,
                    quarantine_storage_key=r["quarantine_storage_key"] if "quarantine_storage_key" in rkeys else None,
                    fast_track_eligible=bool(r["fast_track_eligible"]) if "fast_track_eligible" in rkeys and r["fast_track_eligible"] is not None else True,
                )
            )
        return results


def _parse_iso_dt_or_none(val: Any) -> Optional[datetime]:
    if val is None or val == "":
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    try:
        cleaned = str(val).strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


async def get_evidence_asset_by_id(
    evidence_id: str,
    claim_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    async with get_db_conn() as conn:
        if claim_id:
            row = await conn.fetchrow(
                "SELECT * FROM evidence_assets WHERE evidence_id = $1 AND claim_id = $2 LIMIT 1",
                evidence_id,
                claim_id,
            )
        else:
            row = await conn.fetchrow(
                "SELECT * FROM evidence_assets WHERE evidence_id = $1 LIMIT 1",
                evidence_id,
            )
        return dict(row) if row else None


async def list_quarantined_evidence(
    org_id: str,
    *,
    claim_id: Optional[str] = None,
    limit: int = 100,
    is_platform_admin: bool = False,
) -> List[Dict[str, Any]]:
    async with get_db_conn() as conn:
        if is_platform_admin:
            if claim_id:
                rows = await conn.fetch(
                    """
                    SELECT evidence_id, claim_id, organisation_id, user_id, original_filename,
                           detected_mime, file_size_bytes, shot_role, capture_source,
                           quarantined, quarantine_reason_code, quarantine_storage_key,
                           server_sha256, upload_timestamp
                    FROM evidence_assets
                    WHERE quarantined = TRUE AND claim_id = $1
                    ORDER BY upload_timestamp DESC
                    LIMIT $2
                    """,
                    claim_id,
                    limit,
                )
            else:
                rows = await conn.fetch(
                    """
                    SELECT evidence_id, claim_id, organisation_id, user_id, original_filename,
                           detected_mime, file_size_bytes, shot_role, capture_source,
                           quarantined, quarantine_reason_code, quarantine_storage_key,
                           server_sha256, upload_timestamp
                    FROM evidence_assets
                    WHERE quarantined = TRUE
                    ORDER BY upload_timestamp DESC
                    LIMIT $1
                    """,
                    limit,
                )
        elif claim_id:
            rows = await conn.fetch(
                """
                SELECT evidence_id, claim_id, organisation_id, user_id, original_filename,
                       detected_mime, file_size_bytes, shot_role, capture_source,
                       quarantined, quarantine_reason_code, quarantine_storage_key,
                       server_sha256, upload_timestamp
                FROM evidence_assets
                WHERE quarantined = TRUE AND organisation_id = $1 AND claim_id = $2
                ORDER BY upload_timestamp DESC
                LIMIT $3
                """,
                org_id,
                claim_id,
                limit,
            )
        else:
            rows = await conn.fetch(
                """
                SELECT evidence_id, claim_id, organisation_id, user_id, original_filename,
                       detected_mime, file_size_bytes, shot_role, capture_source,
                       quarantined, quarantine_reason_code, quarantine_storage_key,
                       server_sha256, upload_timestamp
                FROM evidence_assets
                WHERE quarantined = TRUE AND organisation_id = $1
                ORDER BY upload_timestamp DESC
                LIMIT $2
                """,
                org_id,
                limit,
            )
        return [dict(r) for r in rows]


def _resumable_row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    parts_raw = row["received_parts_json"]
    parts = json.loads(parts_raw) if isinstance(parts_raw, str) else list(parts_raw or [])
    cli_sha = row["client_sha256"]
    cap_dt = row["captured_at_client"]
    return {
        "upload_id": row["upload_id"],
        "evidence_id": row["evidence_id"],
        "organisation_id": row["organisation_id"],
        "claim_id": row["claim_id"],
        "created_by_user_id": row["created_by_user_id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "total_bytes": int(row["total_bytes"]),
        "chunk_size_bytes": int(row["chunk_size_bytes"]),
        "uploaded_offset": int(row["uploaded_offset"]),
        "received_parts": parts,
        "storage_bucket": row["storage_bucket"],
        "storage_key": row["storage_key"],
        "client_sha256": cli_sha.strip() if isinstance(cli_sha, str) and cli_sha.strip() else None,
        "shot_role": row["shot_role"],
        "parent_wide_evidence_id": row["parent_wide_evidence_id"],
        "capture_source": row["capture_source"],
        "capture_session_id": row["capture_session_id"],
        "captured_at_client": cap_dt.isoformat() if hasattr(cap_dt, "isoformat") else (str(cap_dt) if cap_dt else None),
        "client_geo_lat": float(row["client_geo_lat"]) if row["client_geo_lat"] is not None else None,
        "client_geo_lon": float(row["client_geo_lon"]) if row["client_geo_lon"] is not None else None,
        "status": row["status"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


async def create_resumable_upload(
    *,
    upload_id: str,
    evidence_id: str,
    organisation_id: str,
    claim_id: Optional[str],
    created_by_user_id: str,
    filename: str,
    content_type: str,
    total_bytes: int,
    chunk_size_bytes: int,
    storage_bucket: str,
    storage_key: str,
    client_sha256: Optional[str] = None,
    shot_role: Optional[str] = None,
    parent_wide_evidence_id: Optional[str] = None,
    capture_source: str = "live_camera",
    capture_session_id: Optional[str] = None,
    captured_at_client: Optional[str] = None,
    client_geo_lat: Optional[float] = None,
    client_geo_lon: Optional[float] = None,
) -> Dict[str, Any]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO evidence_resumable_uploads (
                upload_id, evidence_id, organisation_id, claim_id, created_by_user_id,
                filename, content_type, total_bytes, chunk_size_bytes, uploaded_offset,
                received_parts_json, storage_bucket, storage_key, client_sha256,
                shot_role, parent_wide_evidence_id, capture_source, capture_session_id,
                captured_at_client, client_geo_lat, client_geo_lon, status
            ) VALUES (
                $1, $2, $3, $4, $5,
                $6, $7, $8, $9, 0,
                '[]'::jsonb, $10, $11, $12,
                $13, $14, $15, $16,
                $17, $18, $19, 'in_progress'
            )
            RETURNING *
            """,
            upload_id,
            evidence_id,
            organisation_id or DEFAULT_ORG_ID,
            claim_id,
            created_by_user_id,
            filename,
            content_type,
            int(total_bytes),
            int(chunk_size_bytes),
            storage_bucket,
            storage_key,
            client_sha256.lower().strip() if client_sha256 else None,
            shot_role,
            parent_wide_evidence_id,
            capture_source or "live_camera",
            capture_session_id,
            _parse_iso_dt_or_none(captured_at_client),
            client_geo_lat,
            client_geo_lon,
        )
        assert row is not None
        return _resumable_row_to_dict(row)


async def get_resumable_upload(upload_id: str) -> Optional[Dict[str, Any]]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM evidence_resumable_uploads WHERE upload_id = $1 LIMIT 1",
            upload_id,
        )
        return _resumable_row_to_dict(row) if row else None


async def advance_resumable_upload_offset(
    upload_id: str,
    *,
    new_offset: int,
    received_parts: List[Dict[str, Any]],
) -> Dict[str, Any]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            """
            UPDATE evidence_resumable_uploads
            SET uploaded_offset = $2,
                received_parts_json = $3::jsonb,
                updated_at = NOW()
            WHERE upload_id = $1
            RETURNING *
            """,
            upload_id,
            int(new_offset),
            json.dumps(received_parts),
        )
        assert row is not None
        return _resumable_row_to_dict(row)


async def mark_resumable_upload_completed(upload_id: str, *, status: str = "completed") -> None:
    async with get_db_conn() as conn:
        await conn.execute(
            """
            UPDATE evidence_resumable_uploads
            SET status = $2, updated_at = NOW()
            WHERE upload_id = $1
            """,
            upload_id,
            status,
        )


# ── Live Camera Capture Sessions ───────────────────────
async def create_capture_session(
    user_id: str,
    claim_id: Optional[str],
    instructions: List[str],
    organisation_id: Optional[str] = None,
) -> Dict[str, Any]:
    session_id = f"CAP-2026-{secrets.token_hex(6).upper()}"
    now = datetime.now(timezone.utc)
    resolved_org = organisation_id or DEFAULT_ORG_ID
    async with get_db_tx() as conn:
        if not organisation_id and claim_id:
            resolved_org = (
                await conn.fetchval("SELECT organisation_id FROM claims WHERE id = $1", claim_id)
                or DEFAULT_ORG_ID
            )
        await conn.execute(
            """
            INSERT INTO capture_sessions (session_id, claim_id, user_id, organisation_id, instructions_json, status, created_at)
            VALUES ($1, $2, $3, $4, $5, 'active', $6)
            """,
            session_id,
            claim_id,
            user_id,
            resolved_org,
            json.dumps(instructions),
            now.isoformat(),
        )
    await log_audit_event(
        user_id=user_id,
        claim_id=claim_id,
        organisation_id=resolved_org,
        action="LIVE_CAPTURE_SESSION_STARTED",
        details=f"Guided live capture session {session_id} started with {len(instructions)} instructions.",
        resource_type="capture_session",
        resource_id=session_id,
        outcome="SUCCESS",
    )
    return {
        "session_id": session_id,
        "claim_id": claim_id,
        "instructions": instructions,
        "created_at": now,
    }


async def get_capture_session(session_id: str) -> Optional[Dict[str, Any]]:
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM capture_sessions WHERE session_id = $1", session_id
        )
        return dict(row) if row else None


async def bind_capture_session_to_claim(session_id: str, claim_id: str) -> None:
    async with get_db_tx() as conn:
        await conn.execute(
            "UPDATE capture_sessions SET claim_id = $1 WHERE session_id = $2",
            claim_id,
            session_id,
        )


async def mark_capture_session_completed(
    session_id: str, claim_id: Optional[str] = None
) -> None:
    """Mark a live capture session as completed and permanently bind it to the claim."""
    now = datetime.now(timezone.utc).isoformat()
    async with get_db_tx() as conn:
        if claim_id:
            await conn.execute(
                """
                UPDATE capture_sessions
                SET status = 'completed', completed_at = $1, claim_id = COALESCE(claim_id, $2)
                WHERE session_id = $3
                """,
                now,
                claim_id,
                session_id,
            )
        else:
            await conn.execute(
                "UPDATE capture_sessions SET status = 'completed', completed_at = $1 WHERE session_id = $2",
                now,
                session_id,
            )


# ── Reports & Insurer Submissions Persistence ──────────
async def save_generated_report(
    report_id: str,
    claim_id: str,
    user_id: str,
    version: str,
    dossier_dict: Dict[str, Any],
    canonical_dict: Dict[str, Any],
    pdf_storage_path: str,
    organisation_id: Optional[str] = None,
    storage_bucket: Optional[str] = None,
    storage_key: Optional[str] = None,
    object_version_id: Optional[str] = None,
    *,
    canonical_json_raw: Optional[str] = None,
    pdf_sha256: Optional[str] = None,
    canonical_sha256: Optional[str] = None,
    ledger_head_seq: Optional[int] = None,
    ledger_head_hash: Optional[str] = None,
    ledger_kms_anchor_id: Optional[str] = None,
    ledger_worm_s3_key: Optional[str] = None,
    signature_algorithm: Optional[str] = None,
    signing_cert_fingerprint_sha256: Optional[str] = None,
    cert_pack_pdf_storage_key: Optional[str] = None,
    cert_pack_pdf_sha256: Optional[str] = None,
    cert_pack_hash_report_json: Optional[str] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    canon_str = (
        canonical_json_raw
        if canonical_json_raw is not None
        else json.dumps(canonical_dict, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    )
    async with get_db_tx() as conn:
        resolved_org = organisation_id or (
            await conn.fetchval("SELECT organisation_id FROM claims WHERE id = $1", claim_id)
            or DEFAULT_ORG_ID
        )
        await conn.execute(
            """
            INSERT INTO reports
                (report_id, claim_id, user_id, organisation_id, version, dossier_json, canonical_json,
                 pdf_storage_path, storage_bucket, storage_key, object_version_id, generated_at,
                 pdf_sha256, canonical_sha256, ledger_head_seq, ledger_head_hash,
                 ledger_kms_anchor_id, ledger_worm_s3_key, signature_algorithm,
                 signing_cert_fingerprint_sha256, cert_pack_pdf_storage_key,
                 cert_pack_pdf_sha256, cert_pack_hash_report_json)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                    $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $23)
            """,
            report_id,
            claim_id,
            user_id,
            resolved_org,
            version,
            json.dumps(dossier_dict),
            canon_str,
            pdf_storage_path,
            storage_bucket,
            storage_key,
            object_version_id,
            now,
            pdf_sha256,
            canonical_sha256,
            ledger_head_seq,
            ledger_head_hash,
            ledger_kms_anchor_id,
            ledger_worm_s3_key,
            signature_algorithm,
            signing_cert_fingerprint_sha256,
            cert_pack_pdf_storage_key,
            cert_pack_pdf_sha256,
            cert_pack_hash_report_json,
        )
        from .claims.state_machine import normalize_claim_status, transition_claim_status

        cur_status_raw = await conn.fetchval("SELECT status FROM claims WHERE id = $1", claim_id)
        cur_status = normalize_claim_status(cur_status_raw) if cur_status_raw else ClaimStatus.INTAKE_CONFIRMED.value
        if cur_status in (
            ClaimStatus.INTAKE_CONFIRMED.value,
            ClaimStatus.EVIDENCE_PENDING.value,
            ClaimStatus.VERIFICATION_IN_PROGRESS.value,
            ClaimStatus.REQUIRES_ACTION.value,
        ):
            await transition_claim_status(
                conn,
                claim_id,
                ClaimStatus.DOSSIER_READY,
                actor_id=user_id,
                actor_role="system",
                reason=f"Generated dossier report {report_id} (v{version})",
                extra_updates={"report_status": "generated"},
                title=f"Dossier Ready (v{version})",
            )
        else:
            await conn.execute(
                "UPDATE claims SET report_status = 'generated', updated_at = $1 WHERE id = $2",
                now,
                claim_id,
            )
    verification_url = (
        f"/verify/{report_id}?head={ledger_head_hash.strip()}"
        if ledger_head_hash
        else f"/verify/{report_id}"
    )
    return {
        "report_id": report_id,
        "claim_id": claim_id,
        "user_id": user_id,
        "version": version,
        "dossier": dossier_dict,
        "canonical_schema": canonical_dict,
        "canonical_json_raw": canon_str,
        "pdf_storage_path": pdf_storage_path,
        "storage_bucket": storage_bucket,
        "storage_key": storage_key,
        "object_version_id": object_version_id,
        "pdf_sha256": pdf_sha256,
        "canonical_sha256": canonical_sha256,
        "ledger_head_seq": ledger_head_seq,
        "ledger_head_hash": ledger_head_hash.strip() if ledger_head_hash else None,
        "ledger_kms_anchor_id": ledger_kms_anchor_id,
        "ledger_worm_s3_key": ledger_worm_s3_key,
        "signature_algorithm": signature_algorithm,
        "signing_cert_fingerprint_sha256": signing_cert_fingerprint_sha256.strip() if signing_cert_fingerprint_sha256 else None,
        "cert_pack_pdf_storage_key": cert_pack_pdf_storage_key,
        "cert_pack_pdf_sha256": cert_pack_pdf_sha256,
        "cert_pack_hash_report_json": cert_pack_hash_report_json,
        "certificate_pack_url": f"/api/claims/{claim_id}/certificate-pack?version={version}",
        "certificate_pack_pdf_url": f"/api/claims/{claim_id}/certificate-pack?format=pdf&version={version}",
        "verification_url": verification_url,
        "generated_at": now,
    }


def _row_to_report_dict(r: asyncpg.Record) -> Dict[str, Any]:
    keys = set(r.keys())
    claim_id = r["claim_id"]
    report_id = r["report_id"]
    version = r["version"]
    head_hash_raw = r["ledger_head_hash"] if "ledger_head_hash" in keys else None
    head_hash = head_hash_raw.strip() if isinstance(head_hash_raw, str) and head_hash_raw.strip() else None
    fp_raw = r["signing_cert_fingerprint_sha256"] if "signing_cert_fingerprint_sha256" in keys else None
    fp = fp_raw.strip() if isinstance(fp_raw, str) and fp_raw.strip() else None
    verification_url = f"/verify/{report_id}?head={head_hash}" if head_hash else f"/verify/{report_id}"
    return {
        "report_id": report_id,
        "claim_id": claim_id,
        "user_id": r["user_id"],
        "version": version,
        "dossier": json.loads(r["dossier_json"]),
        "canonical_schema": json.loads(r["canonical_json"]),
        "canonical_json_raw": r["canonical_json"],
        "pdf_storage_path": r["pdf_storage_path"],
        "storage_bucket": r["storage_bucket"] if "storage_bucket" in keys else None,
        "storage_key": r["storage_key"] if "storage_key" in keys else None,
        "object_version_id": r["object_version_id"] if "object_version_id" in keys else None,
        "pdf_sha256": r["pdf_sha256"] if "pdf_sha256" in keys else None,
        "canonical_sha256": r["canonical_sha256"] if "canonical_sha256" in keys else None,
        "ledger_head_seq": int(r["ledger_head_seq"]) if "ledger_head_seq" in keys and r["ledger_head_seq"] is not None else None,
        "ledger_head_hash": head_hash,
        "ledger_kms_anchor_id": r["ledger_kms_anchor_id"] if "ledger_kms_anchor_id" in keys else None,
        "ledger_worm_s3_key": r["ledger_worm_s3_key"] if "ledger_worm_s3_key" in keys else None,
        "signature_algorithm": r["signature_algorithm"] if "signature_algorithm" in keys else None,
        "signing_cert_fingerprint_sha256": fp,
        "cert_pack_pdf_storage_key": r["cert_pack_pdf_storage_key"] if "cert_pack_pdf_storage_key" in keys else None,
        "cert_pack_pdf_sha256": r["cert_pack_pdf_sha256"] if "cert_pack_pdf_sha256" in keys else None,
        "cert_pack_hash_report_json": r["cert_pack_hash_report_json"] if "cert_pack_hash_report_json" in keys else None,
        "pdf_download_url": f"/api/claims/{claim_id}/report/pdf?version={version}",
        "json_download_url": f"/api/claims/{claim_id}/report/json?version={version}",
        "certificate_pack_url": f"/api/claims/{claim_id}/certificate-pack?version={version}",
        "certificate_pack_pdf_url": f"/api/claims/{claim_id}/certificate-pack?format=pdf&version={version}",
        "verification_url": verification_url,
        "generated_at": r["generated_at"],
    }


async def get_claim_reports(claim_id: str) -> List[Dict[str, Any]]:
    async with get_db_tx() as conn:
        rows = await conn.fetch(
            "SELECT * FROM reports WHERE claim_id = $1 ORDER BY generated_at DESC",
            claim_id,
        )
        return [_row_to_report_dict(r) for r in rows]


async def get_report_by_id(report_id: str) -> Optional[Dict[str, Any]]:
    """Fetch a single report record by report_id (used by non-PII /verify/{report_id} endpoint)."""
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM reports WHERE report_id = $1 LIMIT 1",
            report_id,
        )
        return _row_to_report_dict(row) if row else None


async def get_total_insurer_submissions_count() -> int:
    async with get_db_tx() as conn:
        return int(await conn.fetchval("SELECT COUNT(*) FROM insurer_submissions"))


async def save_insurer_submission(
    submission_id: str,
    claim_id: str,
    recipient: str,
    recipient_display_name: str,
    adapter_payload: Dict[str, Any],
    delivery_status: str,
    insurer_claim_reference: str,
    processing_status: str,
    pipeline_steps: List[Dict[str, str]],
    organisation_id: Optional[str] = None,
) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    async with get_db_tx() as conn:
        resolved_org = organisation_id or (
            await conn.fetchval("SELECT organisation_id FROM claims WHERE id = $1", claim_id)
            or DEFAULT_ORG_ID
        )
        await conn.execute(
            """
            INSERT INTO insurer_submissions
                (submission_id, claim_id, organisation_id, recipient, recipient_display_name, adapter_payload_json,
                 delivery_status, insurer_claim_reference, processing_status, pipeline_steps_json, submitted_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            ON CONFLICT (submission_id) DO UPDATE SET
                claim_id = EXCLUDED.claim_id,
                organisation_id = EXCLUDED.organisation_id,
                recipient = EXCLUDED.recipient,
                recipient_display_name = EXCLUDED.recipient_display_name,
                adapter_payload_json = EXCLUDED.adapter_payload_json,
                delivery_status = EXCLUDED.delivery_status,
                insurer_claim_reference = EXCLUDED.insurer_claim_reference,
                processing_status = EXCLUDED.processing_status,
                pipeline_steps_json = EXCLUDED.pipeline_steps_json,
                submitted_at = EXCLUDED.submitted_at
            """,
            submission_id,
            claim_id,
            resolved_org,
            recipient,
            recipient_display_name,
            json.dumps(adapter_payload),
            delivery_status,
            insurer_claim_reference,
            processing_status,
            json.dumps(pipeline_steps),
            now,
        )
        await conn.execute(
            "UPDATE claims SET insurer_submission_status = $1, updated_at = $2 WHERE id = $3",
            "simulated_submitted",
            now,
            claim_id,
        )
    return {
        "submission_id": submission_id,
        "claim_id": claim_id,
        "recipient": recipient,
        "recipient_display_name": recipient_display_name,
        "delivery_status": delivery_status,
        "insurer_claim_reference": insurer_claim_reference,
        "processing_status": processing_status,
        "pipeline_steps": pipeline_steps,
        "mapped_payload_preview": adapter_payload,
        "submitted_at": now,
        "disclaimer": "Demo only — not a real insurer submission",
    }


async def get_claim_insurer_submissions(claim_id: str) -> List[Dict[str, Any]]:
    async with get_db_tx() as conn:
        rows = await conn.fetch(
            "SELECT * FROM insurer_submissions WHERE claim_id = $1 ORDER BY submitted_at DESC",
            claim_id,
        )
        return [
            {
                "submission_id": r["submission_id"],
                "claim_id": r["claim_id"],
                "recipient": r["recipient"],
                "recipient_display_name": r["recipient_display_name"],
                "delivery_status": r["delivery_status"],
                "insurer_claim_reference": r["insurer_claim_reference"],
                "processing_status": r["processing_status"],
                "pipeline_steps": json.loads(r["pipeline_steps_json"] or "[]"),
                "mapped_payload_preview": json.loads(r["adapter_payload_json"] or "{}"),
                "submitted_at": r["submitted_at"],
                "disclaimer": "Demo only — not a real insurer submission",
            }
            for r in rows
        ]


async def get_user_audit_logs(user_id: str, limit: int = 25) -> List[Dict[str, Any]]:
    async with get_db_tx() as conn:
        rows = await conn.fetch(
            "SELECT * FROM audit_logs WHERE user_id = $1 ORDER BY timestamp DESC LIMIT $2",
            user_id,
            limit,
        )
        return [dict(r) for r in rows]


# ── Sprint 1.4: 5-Stage Evidence Verifications Persistence ─────────────────
async def save_evidence_verification(record: Dict[str, Any]) -> None:
    """Persist a 5-stage evidence verification result to PostgreSQL."""
    org_id = str(record.get("organisation_id") or DEFAULT_ORG_ID)
    created_by = str(record.get("created_by_user_id") or "USR-100001")
    evidence_id = record.get("evidence_id")
    stage1 = (record.get("stage_results") or {}).get("stage1_integrity") or {}
    storage_bucket = record.get("storage_bucket") or stage1.get("storage_bucket")
    storage_key = record.get("storage_key") or stage1.get("storage_key")
    object_version_id = record.get("object_version_id") or stage1.get("object_version_id")
    object_lock_mode = record.get("object_lock_mode") or stage1.get("object_lock_mode")
    object_lock_retain_until = record.get("object_lock_retain_until") or stage1.get("object_lock_retain_until")
    erasure_status = str(record.get("erasure_status") or "active")
    erased_at = record.get("erased_at")
    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO evidence_verifications (
                id, organisation_id, created_by_user_id, evidence_id, filename, sha256, decision, spoof_risk,
                predicted_spoof_class, vehicle_detected, damage_count, stage_results_json,
                reasons_json, processing_time_ms, created_at,
                storage_bucket, storage_key, object_version_id, object_lock_mode,
                object_lock_retain_until, erasure_status, erased_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22)
            ON CONFLICT (id) DO UPDATE SET
                organisation_id = EXCLUDED.organisation_id,
                created_by_user_id = EXCLUDED.created_by_user_id,
                evidence_id = COALESCE(EXCLUDED.evidence_id, evidence_verifications.evidence_id),
                filename = EXCLUDED.filename,
                sha256 = EXCLUDED.sha256,
                decision = EXCLUDED.decision,
                spoof_risk = EXCLUDED.spoof_risk,
                predicted_spoof_class = EXCLUDED.predicted_spoof_class,
                vehicle_detected = EXCLUDED.vehicle_detected,
                damage_count = EXCLUDED.damage_count,
                stage_results_json = EXCLUDED.stage_results_json,
                reasons_json = EXCLUDED.reasons_json,
                processing_time_ms = EXCLUDED.processing_time_ms,
                created_at = EXCLUDED.created_at,
                storage_bucket = COALESCE(EXCLUDED.storage_bucket, evidence_verifications.storage_bucket),
                storage_key = COALESCE(EXCLUDED.storage_key, evidence_verifications.storage_key),
                object_version_id = COALESCE(EXCLUDED.object_version_id, evidence_verifications.object_version_id),
                object_lock_mode = COALESCE(EXCLUDED.object_lock_mode, evidence_verifications.object_lock_mode),
                object_lock_retain_until = COALESCE(EXCLUDED.object_lock_retain_until, evidence_verifications.object_lock_retain_until),
                erasure_status = EXCLUDED.erasure_status,
                erased_at = COALESCE(EXCLUDED.erased_at, evidence_verifications.erased_at)
            """,
            record["id"],
            org_id,
            created_by,
            evidence_id,
            record["filename"],
            record["sha256"],
            record["decision"],
            float(record["spoof_risk"]),
            record["predicted_spoof_class"],
            int(bool(record["vehicle_detected"])),
            int(record["damage_count"]),
            json.dumps(record["stage_results"]),
            json.dumps(record["reasons"]),
            float(record["processing_time_ms"]),
            record["created_at"],
            storage_bucket,
            storage_key,
            object_version_id,
            object_lock_mode,
            object_lock_retain_until,
            erasure_status,
            erased_at,
        )


async def save_evidence_verification_idempotent(record: Dict[str, Any]) -> tuple[str, bool]:
    """
    Atomically persist at most ONE final verdict row per `evidence_id` under partial unique index
    `uq_evidence_verifications_evidence_id`. Returns `(verification_id, inserted_now)`.
    """
    evidence_id = record.get("evidence_id")
    if not evidence_id:
        await save_evidence_verification(record)
        return str(record["id"]), True

    org_id = str(record.get("organisation_id") or DEFAULT_ORG_ID)
    created_by = str(record.get("created_by_user_id") or "USR-100001")
    stage1 = (record.get("stage_results") or {}).get("stage1_integrity") or {}
    storage_bucket = record.get("storage_bucket") or stage1.get("storage_bucket")
    storage_key = record.get("storage_key") or stage1.get("storage_key")
    object_version_id = record.get("object_version_id") or stage1.get("object_version_id")
    object_lock_mode = record.get("object_lock_mode") or stage1.get("object_lock_mode")
    object_lock_retain_until = record.get("object_lock_retain_until") or stage1.get("object_lock_retain_until")
    erasure_status = str(record.get("erasure_status") or "active")
    erased_at = record.get("erased_at")

    async with get_db_tx() as conn:
        inserted_id = await conn.fetchval(
            """
            INSERT INTO evidence_verifications (
                id, organisation_id, created_by_user_id, evidence_id, filename, sha256, decision, spoof_risk,
                predicted_spoof_class, vehicle_detected, damage_count, stage_results_json,
                reasons_json, processing_time_ms, created_at,
                storage_bucket, storage_key, object_version_id, object_lock_mode,
                object_lock_retain_until, erasure_status, erased_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22)
            ON CONFLICT (evidence_id) WHERE evidence_id IS NOT NULL DO NOTHING
            RETURNING id
            """,
            record["id"],
            org_id,
            created_by,
            evidence_id,
            record["filename"],
            record["sha256"],
            record["decision"],
            float(record["spoof_risk"]),
            record["predicted_spoof_class"],
            int(bool(record["vehicle_detected"])),
            int(record["damage_count"]),
            json.dumps(record["stage_results"]),
            json.dumps(record["reasons"]),
            float(record["processing_time_ms"]),
            record["created_at"],
            storage_bucket,
            storage_key,
            object_version_id,
            object_lock_mode,
            object_lock_retain_until,
            erasure_status,
            erased_at,
        )
        if inserted_id:
            return str(inserted_id), True
        existing_id = await conn.fetchval(
            "SELECT id FROM evidence_verifications WHERE evidence_id = $1 LIMIT 1",
            evidence_id,
        )
        return str(existing_id or record["id"]), False


async def get_evidence_verification_by_evidence_id(evidence_id: str) -> Optional[Dict[str, Any]]:
    """Fetch existing 5-stage verification row by logical `evidence_id` (worker idempotency check)."""
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM evidence_verifications WHERE evidence_id = $1 LIMIT 1",
            evidence_id,
        )
        return _row_to_verification_dict(row) if row else None


def _row_to_verification_dict(r: asyncpg.Record) -> Dict[str, Any]:
    keys = set(r.keys())
    stage_results = json.loads(r["stage_results_json"] or "{}")
    cost_estimate = stage_results.get("cost_estimate")
    if cost_estimate is None:
        from .evidence.cost_estimator import estimate_damage_cost

        damages = (stage_results.get("stage3b_damage") or {}).get("detections", [])
        cost_estimate = estimate_damage_cost(damages=damages, decision=r["decision"])
    claimed_vt = stage_results.get("claimed_vehicle_type", "four_wheeler")
    detected_vc = stage_results.get(
        "detected_vehicle_category",
        (stage_results.get("stage3b_damage") or {}).get("resolved_vehicle_category")
        or (stage_results.get("stage3a_vehicle") or {}).get("detected_vehicle_category")
        or "unknown",
    )
    mismatch = bool(stage_results.get("vehicle_category_mismatch", False))
    return {
        "id": r["id"],
        "organisation_id": r["organisation_id"] if "organisation_id" in keys and r["organisation_id"] else DEFAULT_ORG_ID,
        "created_by_user_id": r["created_by_user_id"] if "created_by_user_id" in keys and r["created_by_user_id"] else "USR-100001",
        "evidence_id": r["evidence_id"] if "evidence_id" in keys else None,
        "filename": r["filename"],
        "sha256": r["sha256"],
        "decision": r["decision"],
        "claimed_vehicle_type": claimed_vt,
        "detected_vehicle_category": detected_vc,
        "vehicle_category_mismatch": mismatch,
        "spoof_risk": r["spoof_risk"],
        "predicted_spoof_class": r["predicted_spoof_class"],
        "vehicle_detected": bool(r["vehicle_detected"]),
        "damage_count": r["damage_count"],
        "cost_estimate": cost_estimate,
        "stage_results": stage_results,
        "linked_claim": stage_results.get("linked_claim"),
        "reasons": json.loads(r["reasons_json"] or "[]"),
        "storage_bucket": r["storage_bucket"] if "storage_bucket" in keys else None,
        "storage_key": r["storage_key"] if "storage_key" in keys else None,
        "object_version_id": r["object_version_id"] if "object_version_id" in keys else None,
        "object_lock_mode": r["object_lock_mode"] if "object_lock_mode" in keys else None,
        "object_lock_retain_until": r["object_lock_retain_until"] if "object_lock_retain_until" in keys else None,
        "erasure_status": (r["erasure_status"] if "erasure_status" in keys and r["erasure_status"] else "active"),
        "erased_at": r["erased_at"] if "erased_at" in keys else None,
        "processing_time_ms": r["processing_time_ms"],
        "created_at": r["created_at"],
    }


async def mark_evidence_verification_erased(
    verification_id: str,
    erased_at: str,
    erasure_status: str = "LOGICALLY_ERASED_PII_DETACHED",
) -> None:
    """Mark an evidence verification record logically erased (PII detached) in PostgreSQL."""
    async with get_db_tx() as conn:
        await conn.execute(
            """
            UPDATE evidence_verifications
            SET erasure_status = $1, erased_at = $2
            WHERE id = $3
            """,
            erasure_status,
            erased_at,
            verification_id,
        )


async def update_evidence_verification_record(
    verification_id: str,
    decision: str,
    stage_results: Dict[str, Any],
    reasons: List[str],
) -> Optional[Dict[str, Any]]:
    """Update decision, stage_results_json, and reasons_json for an existing verification."""
    async with get_db_tx() as conn:
        await conn.execute(
            """
            UPDATE evidence_verifications
            SET decision = $1, stage_results_json = $2, reasons_json = $3
            WHERE id = $4
            """,
            decision,
            json.dumps(stage_results),
            json.dumps(reasons),
            verification_id,
        )
    return await get_evidence_verification_by_id(verification_id)


async def get_evidence_verification_history(
    limit: int = 50,
    org_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    actor_role: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Return recent 5-stage evidence verification runs ordered newest-first, scoped via RLS when caller context provided."""
    enforce_rls = bool(org_id or actor_role)
    async with get_db_tx(
        customer_id=actor_id,
        org_id=org_id,
        role=actor_role,
        enforce_app_role=enforce_rls,
    ) as conn:
        rows = await conn.fetch(
            "SELECT * FROM evidence_verifications ORDER BY created_at DESC LIMIT $1",
            limit,
        )
        return [_row_to_verification_dict(r) for r in rows]


async def get_evidence_verification_by_id(
    verification_id: str,
    org_id: Optional[str] = None,
    actor_id: Optional[str] = None,
    actor_role: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return a single 5-stage verification record by UUID."""
    enforce_rls = bool(org_id or actor_role)
    async with get_db_tx(
        customer_id=actor_id,
        org_id=org_id,
        role=actor_role,
        enforce_app_role=enforce_rls,
    ) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM evidence_verifications WHERE id = $1",
            verification_id,
        )
        return _row_to_verification_dict(row) if row else None


async def get_organisation_processing_mode(org_id: Optional[str]) -> str:
    """Fetch org-level processing_mode ('standard' | 'india_only'), defaulting safely to 'standard'."""
    if not org_id:
        return "standard"
    try:
        async with get_db_conn() as conn:
            val = await conn.fetchval(
                "SELECT processing_mode FROM organisations WHERE id = $1",
                org_id,
            )
            cleaned = str(val or "standard").strip().lower()
            return "india_only" if cleaned == "india_only" else "standard"
    except Exception:
        return "standard"


async def set_organisation_processing_mode(org_id: str, processing_mode: str) -> str:
    """Update org-level processing_mode ('standard' | 'india_only')."""
    mode = (processing_mode or "").strip().lower()
    if mode not in ("standard", "india_only"):
        raise ValueError(f"Unsupported processing_mode '{processing_mode}'. Expected 'standard' or 'india_only'.")
    now_iso = datetime.now(timezone.utc).isoformat()
    async with get_db_tx() as conn:
        await conn.execute(
            "UPDATE organisations SET processing_mode = $1, updated_at = $2 WHERE id = $3",
            mode,
            now_iso,
            org_id,
        )
    return mode
