"""ClaimSathi AI — Stage 2 PostgreSQL-Only Foundation & Alembic Migration Tests (S2.1 / G-07).

Tests:
1. Rejection of sqlite:// DATABASE_URL at settings/configuration validation.
2. AsyncPG connection pool open/acquire/close lifecycle and UTC session timezone enforcement.
3. PostgreSQL asyncpg Record dual access (column name and tuple index).
4. Foreign key enforcement rejecting orphan child rows (claim_fields, user_consents).
5. Single Alembic migration chain (0001_baseline_schema -> 0002_rls_zero_bypass) & upgrade/downgrade roundtrip.
6. Transactional cascade claim deletion preserving immutable audit_logs.
7. Cross-customer authorization on DELETE /api/claims/{claim_id} and sanitized error handling.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import asyncpg
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.auth import create_access_token
from app.config import Settings, get_settings
from app.database import (
    close_db_pool,
    delete_claim_record,
    get_alembic_revision_history,
    get_claim,
    get_db_tx,
    init_db,
    insert_claim,
    log_audit_event,
    open_db_pool,
    verify_postgres_foreign_keys,
)
from app.main import app
from app.models import ClaimRecord, ClaimStatus

BACKEND_DIR = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def setup_test_db():
    asyncio.run(init_db())
    yield


def test_sqlite_url_rejected_at_startup():
    """Verify sqlite:// DATABASE_URL is strictly rejected in Stage 2 (S2.1)."""
    with pytest.raises(ValidationError, match="SQLite is retired"):
        Settings(database_url="sqlite:///./claimsathi.db")
    with pytest.raises(ValidationError, match="SQLite is retired"):
        Settings(database_url="sqlite+driver:///./claimsathi.db")


@pytest.mark.asyncio
async def test_postgres_timezone_utc_and_pool_lifecycle():
    """Verify asyncpg pool opens cleanly, enforces UTC timezone, and closes without leaks."""
    pool = await open_db_pool()
    assert pool is not None
    try:
        async with get_db_tx() as conn:
            tz = await conn.fetchval("SHOW TIME ZONE")
            assert str(tz).upper() == "UTC"
    finally:
        await close_db_pool()


@pytest.mark.asyncio
async def test_postgres_row_dual_access():
    """Verify asyncpg.Record enables both column name lookup and positional index access."""
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            "SELECT customer_id, name, email FROM users WHERE customer_id = $1",
            "USR-100001",
        )
        assert row is not None
        assert row[0] == "USR-100001"
        assert row[1] == "Rahul Sharma"
        assert row["customer_id"] == "USR-100001"
        assert row["name"] == "Rahul Sharma"
        assert row["email"] == "rahul.sharma@claimsathi.in"


@pytest.mark.asyncio
async def test_foreign_key_rejection_on_orphan_insert():
    """Verify PostgreSQL FK constraint rejects orphan claim_fields without a parent claim."""
    fake_claim_id = f"CS-NONEXISTENT-{uuid4().hex[:6]}"
    async with get_db_tx() as conn:
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                """
                INSERT INTO claim_fields (claim_id, field_name, label, value, updated_at)
                VALUES ($1, 'vehicle_type', 'Vehicle Type', 'car', '2026-01-01T00:00:00Z')
                """,
                fake_claim_id,
            )


@pytest.mark.asyncio
async def test_foreign_key_rejection_on_orphan_consent():
    """Verify PostgreSQL FK constraint rejects user_consents without a parent user."""
    fake_user_id = f"USR-FAKE-{uuid4().hex[:6]}"
    async with get_db_tx() as conn:
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await conn.execute(
                """
                INSERT INTO user_consents (consent_id, user_id, consented_at)
                VALUES ($1, $2, '2026-01-01T00:00:00Z')
                """,
                f"CNS-FAKE-{uuid4().hex[:4]}",
                fake_user_id,
            )


@pytest.mark.asyncio
async def test_alembic_revisions_applied_and_fks_validated():
    """Verify Alembic head revision is applied and all PostgreSQL FKs are validated."""
    revs = await get_alembic_revision_history()
    assert "0017_b2b_filer_workspace" in revs

    fk_report = await verify_postgres_foreign_keys()
    assert fk_report["total_foreign_keys"] >= 14
    assert fk_report["invalid_constraints"] == []


def test_alembic_downgrade_and_upgrade_roundtrip():
    """Execute full Alembic upgrade -> downgrade base -> upgrade head on an isolated scratch DB."""
    base_url = os.environ["DATABASE_URL"]
    admin_url = base_url.rsplit("/", 1)[0] + "/postgres"
    scratch_db = f"claimsathi_roundtrip_{uuid4().hex[:6]}"
    scratch_url = base_url.rsplit("/", 1)[0] + f"/{scratch_db}"

    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE {scratch_db};")

    prev_url = os.environ.get("DATABASE_URL")
    try:
        os.environ["DATABASE_URL"] = scratch_url
        cfg = Config(str(BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))

        command.upgrade(cfg, "head")
        with psycopg.connect(scratch_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.claims'), version_num FROM alembic_version;")
                row = cur.fetchone()
                assert row[0] == "claims"
                assert row[1] == "0017_b2b_filer_workspace"

        command.downgrade(cfg, "base")
        with psycopg.connect(scratch_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.claims');")
                assert cur.fetchone()[0] is None

        command.upgrade(cfg, "head")
        with psycopg.connect(scratch_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.evidence_verifications'), version_num FROM alembic_version;")
                row = cur.fetchone()
                assert row[0] == "evidence_verifications"
                assert row[1] == "0017_b2b_filer_workspace"
    finally:
        if prev_url:
            os.environ["DATABASE_URL"] = prev_url
        with psycopg.connect(admin_url, autocommit=True) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s;",
                    (scratch_db,),
                )
                cur.execute(f"DROP DATABASE IF EXISTS {scratch_db};")


@pytest.mark.asyncio
async def test_migration_and_init_db_idempotency():
    """Calling init_db repeatedly against PostgreSQL must be strictly idempotent."""
    for _ in range(3):
        await init_db()
    fk_report = await verify_postgres_foreign_keys()
    assert fk_report["invalid_constraints"] == []


@pytest.mark.asyncio
async def test_cascade_claim_deletion_preserves_audit_logs():
    """delete_claim_record removes child rows while preserving immutable audit_logs."""
    claim_id = f"CS-TEST-CASCADE-{uuid4().hex[:6]}"
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    claim = ClaimRecord(
        id=claim_id,
        customer_id="USR-100001",
        insurance_type="motor",
        policy_reference="POL-CASCADE-TEST",
        insurer_name="Bharat General Insurance",
        policy_type="Comprehensive Motor Policy",
        incident_location="Test City",
        incident_date="2026-11-12",
        vehicle_type="car",
        damage_description="Bumper crack test",
        people_involved="Self",
        injuries_reported="None",
        detailed_statement="Testing cascade delete",
        transcript="Test transcript",
        status=ClaimStatus.CONFIRMED,
        customer_confirmation=True,
        is_demo=False,
        created_at=now,
        updated_at=now,
    )
    await insert_claim(claim)

    evidence_id = f"EVD-{uuid4().hex[:8]}"
    check_id = f"CHK-{uuid4().hex[:8]}"
    report_id = f"REP-{uuid4().hex[:8]}"

    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO claim_fields (claim_id, field_name, label, value, updated_at)
            VALUES ($1, 'vehicle_type', 'Vehicle Type', 'car', $2)
            """,
            claim_id,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO timeline_events (claim_id, timestamp, title, description)
            VALUES ($1, $2, 'Milestone', 'Test Milestone')
            """,
            claim_id,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO evidence_assets
                (evidence_id, claim_id, user_id, label, media_type, capture_method,
                 original_filename, detected_mime, file_size_bytes, storage_path, upload_timestamp)
            VALUES ($1, $2, 'USR-100001', 'damage', 'image', 'upload', 'test.jpg', 'image/jpeg', 100, 'uploads/test.jpg', $3)
            """,
            evidence_id,
            claim_id,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO evidence_checks
                (check_id, evidence_id, claim_id, sha256_hash, provenance_result, provenance_system_response, checked_at)
            VALUES ($1, $2, $3, 'dummyhash', 'authentic', 'valid', $4)
            """,
            check_id,
            evidence_id,
            claim_id,
            now_iso,
        )
        await conn.execute(
            """
            INSERT INTO reports
                (report_id, claim_id, user_id, version, dossier_json, canonical_json, pdf_storage_path, generated_at)
            VALUES ($1, $2, 'USR-100001', '1.0', '{}', '{}', 'reports/test.pdf', $3)
            """,
            report_id,
            claim_id,
            now_iso,
        )

    await log_audit_event(
        user_id="USR-100001",
        claim_id=claim_id,
        action="TEST_ACTION_BEFORE_DELETE",
        details="Logging event prior to delete",
    )

    deleted = await delete_claim_record(claim_id)
    assert deleted is True

    async with get_db_tx() as conn:
        assert int(await conn.fetchval("SELECT COUNT(*) FROM claims WHERE id = $1", claim_id)) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM claim_fields WHERE claim_id = $1", claim_id)) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM evidence_assets WHERE claim_id = $1", claim_id)) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM evidence_checks WHERE claim_id = $1", claim_id)) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM reports WHERE claim_id = $1", claim_id)) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM timeline_events WHERE claim_id = $1", claim_id)) == 0
        assert int(await conn.fetchval("SELECT COUNT(*) FROM audit_logs WHERE claim_id = $1", claim_id)) >= 1


@pytest.mark.asyncio
async def test_api_delete_claim_authorization_and_cross_customer_rejection():
    """Verify DELETE /api/claims/{claim_id} enforces cross-customer isolation and auth."""
    token_rahul = create_access_token(
        customer_id="USR-100001",
        email="rahul.sharma@claimsathi.in",
        name="Rahul Sharma",
    )
    token_shankar = create_access_token(
        customer_id="USR-100002",
        email="saishankar.reddy@claimsathi.in",
        name="Sai Shankar Reddy",
    )

    headers_rahul = {"Authorization": f"Bearer {token_rahul}"}
    headers_shankar = {"Authorization": f"Bearer {token_shankar}"}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        create_res = await client.post(
            "/api/claims/",
            headers=headers_rahul,
            json={
                "policy_reference": "MOT-DEL-AUTH-TEST",
                "incident_location": "Indiranagar, Bengaluru",
                "incident_date": "2026-11-12",
                "vehicle_type": "car",
                "damage_description": "Front bumper cracked",
                "transcript": "Front bumper cracked in parking",
            },
        )
        assert create_res.status_code == 201
        claim_id = create_res.json()["id"]

        cross_del_res = await client.delete(f"/api/claims/{claim_id}", headers=headers_shankar)
        assert cross_del_res.status_code == 403

        settings = get_settings()
        orig_env = settings.app_env
        try:
            settings.app_env = "production"
            anon_del_res = await client.delete(f"/api/claims/{claim_id}")
            assert anon_del_res.status_code == 401
        finally:
            settings.app_env = orig_env

        auth_del_res = await client.delete(f"/api/claims/{claim_id}", headers=headers_rahul)
        assert auth_del_res.status_code == 200
        assert (await client.get(f"/api/claims/{claim_id}", headers=headers_rahul)).status_code == 404
        assert (await client.delete(f"/api/claims/{claim_id}", headers=headers_rahul)).status_code == 404


@pytest.mark.asyncio
async def test_database_error_handling_no_internal_stack_leakage():
    """Verify querying malformed claim IDs never leaks internal SQL tracebacks."""
    token_rahul = create_access_token(
        customer_id="USR-100001",
        email="rahul.sharma@claimsathi.in",
        name="Rahul Sharma",
    )
    headers = {"Authorization": f"Bearer {token_rahul}"}

    malicious_ids = [
        "CS-' OR 1=1 --",
        "CS-../../../etc/passwd",
        "CS-<script>alert(1)</script>",
        "CS-" + "A" * 500,
    ]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for mal_id in malicious_ids:
            res = await client.get(f"/api/claims/{mal_id}", headers=headers)
            assert res.status_code in (404, 422)
            assert "Traceback" not in res.text
            assert "SELECT" not in res.text
            assert "asyncpg" not in res.text
