"""DBA Tamper, Truncation, Immutability Trigger & WORM Anchor Tests for Evidence Ledger [S3.1][G-08][A8].

Validates:
1. PostgreSQL immutability triggers & least-privilege `claimsathi_app` grants block UPDATE/DELETE/TRUNCATE.
2. Superuser modifying 1 char in a middle row -> `verify_ledger` & CLI pinpoint exact `seq`.
3. Superuser deleting a middle row -> `verify_ledger` pinpoints exact `seq` (`SEQ_GAP_DETECTED`).
4. Superuser inserting a rogue row -> `verify_ledger` pinpoints exact rogue `seq`.
5. Superuser truncating trailing rows back to an older sequence -> WORM signed head catches
   `HEAD_TRUNCATED_BELOW_WORM_ANCHOR`.
6. Concurrent writers produce a contiguous fork-free chain; dossier generation signs & anchors
   a WORM head into S3; `python -m app.ledger.verify` CLI exits 0 clean / 1 tampered.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from httpx import ASGITransport, AsyncClient

from app.auth import create_access_token
from app.config import get_settings
from app.database import close_db_pool, init_db, open_db_pool
from app.ledger import (
    LocalHsmLedgerSigner,
    append_ledger_event,
    get_ledger_kms_signer,
    sign_and_anchor_ledger_head,
    verify_ledger,
)
from app.main import app
from app.storage import get_storage_service

BACKEND_DIR = Path(__file__).resolve().parents[1]
transport = ASGITransport(app=app)


def _headers(user_id: str = "USR-100001", role: str = "claimant", org_id: str = "ORG-DEFAULT") -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name=user_id,
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


@asynccontextmanager
async def _isolated_ledger_env():
    """Provision an isolated scratch Postgres DB + unique WORM anchor prefix for destructive tamper tests."""
    base_url = os.environ["DATABASE_URL"]
    admin_url = base_url.rsplit("/", 1)[0] + "/postgres"
    scratch_db = f"claimsathi_ledger_{uuid4().hex[:8]}"
    scratch_url = base_url.rsplit("/", 1)[0] + f"/{scratch_db}"
    anchor_prefix = f"anchors-test-{uuid4().hex[:8]}"

    with psycopg.connect(admin_url, autocommit=True) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute(f"CREATE DATABASE {scratch_db};")

    prev_url = os.environ.get("DATABASE_URL")
    prev_cs_url = os.environ.get("CLAIMSATHI_DATABASE_URL")
    settings = get_settings()
    prev_settings_url = settings.database_url
    await close_db_pool()

    try:
        os.environ["DATABASE_URL"] = scratch_url
        os.environ["CLAIMSATHI_DATABASE_URL"] = scratch_url
        settings.database_url = scratch_url

        cfg = Config(str(BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
        command.upgrade(cfg, "head")
        await open_db_pool()
        await init_db()

        signer = LocalHsmLedgerSigner(key_id=f"test-kms-{uuid4().hex[:6]}")
        yield scratch_url, anchor_prefix, signer
    finally:
        await close_db_pool()
        if prev_url is not None:
            os.environ["DATABASE_URL"] = prev_url
        if prev_cs_url is not None:
            os.environ["CLAIMSATHI_DATABASE_URL"] = prev_cs_url
        settings.database_url = prev_settings_url
        with psycopg.connect(admin_url, autocommit=True) as admin_conn:
            with admin_conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s;",
                    (scratch_db,),
                )
                cur.execute(f"DROP DATABASE IF EXISTS {scratch_db};")


async def _seed_chain(n: int = 5) -> list[dict]:
    entries = []
    for i in range(1, n + 1):
        entry = await append_ledger_event(
            organisation_id="ORG-DEFAULT",
            claim_id=None,
            event_type="evidence_captured",
            actor_id="USR-100001",
            payload={"step": i, "evidence_id": f"EVD-{i:04d}", "sha256": f"{i:064x}"},
        )
        entries.append(entry)
    return entries


def _write_pub_key_temp(tmp_path: Path, pub_pem: bytes) -> Path:
    p = tmp_path / "ledger_pub.pem"
    p.write_bytes(pub_pem)
    return p


@pytest.mark.asyncio
async def test_db_triggers_and_app_role_block_update_delete_truncate():
    """Both claimsathi_app AND DB owner/superuser cannot UPDATE/DELETE/TRUNCATE with triggers enabled."""
    async with _isolated_ledger_env() as (scratch_url, anchor_prefix, signer):
        await _seed_chain(3)
        head = await sign_and_anchor_ledger_head(signer=signer, anchor_prefix=anchor_prefix)
        assert head is not None

        conn = await asyncpg.connect(scratch_url)
        try:
            # 1. Owner/superuser UPDATE, DELETE, TRUNCATE blocked by DB trigger
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute("UPDATE evidence_ledger SET actor_id = 'EVIL' WHERE seq = 1")
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute("DELETE FROM evidence_ledger WHERE seq = 1")
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute("TRUNCATE TABLE evidence_ledger CASCADE")
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute("DELETE FROM evidence_ledger_heads")

            # 2. Least-privilege claimsathi_app role revoked from UPDATE/DELETE/TRUNCATE
            for stmt in (
                "UPDATE evidence_ledger SET actor_id = 'EVIL' WHERE seq = 1",
                "DELETE FROM evidence_ledger WHERE seq = 1",
                "TRUNCATE TABLE evidence_ledger CASCADE",
            ):
                async with conn.transaction():
                    await conn.execute("SET LOCAL ROLE claimsathi_app")
                    await conn.execute("SELECT set_config('app.current_org_id', 'ORG-DEFAULT', true)")
                    await conn.execute("SELECT set_config('app.current_role', 'org_admin', true)")
                    with pytest.raises(asyncpg.InsufficientPrivilegeError):
                        await conn.execute(stmt)
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_dba_middle_row_one_char_mutation_detected_at_exact_seq(tmp_path: Path):
    """Superuser mutating 1 char in middle row seq=3 is pinpointed exactly by verifier & CLI."""
    async with _isolated_ledger_env() as (scratch_url, anchor_prefix, signer):
        await _seed_chain(5)
        await sign_and_anchor_ledger_head(signer=signer, anchor_prefix=anchor_prefix)

        # Clean baseline passes
        ok_report = await verify_ledger(
            public_key_pem=signer.get_public_key_pem(),
            require_worm_anchor=True,
            anchor_prefix=anchor_prefix,
        )
        assert ok_report["passed"] is True
        assert ok_report["total_entries"] == 5

        # DBA disables trigger, flips 1 char in row seq=3, re-enables trigger
        with psycopg.connect(scratch_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE evidence_ledger DISABLE TRIGGER trg_block_evidence_ledger_mutation;")
                cur.execute(
                    """
                    UPDATE evidence_ledger
                    SET payload_canonical_json = jsonb_set(payload_canonical_json, '{evidence_id}', '"EVD-9003"')
                    WHERE seq = 3;
                    """
                )
                cur.execute("ALTER TABLE evidence_ledger ENABLE TRIGGER trg_block_evidence_ledger_mutation;")

        tamper_report = await verify_ledger(
            public_key_pem=signer.get_public_key_pem(),
            require_worm_anchor=True,
            anchor_prefix=anchor_prefix,
        )
        assert tamper_report["passed"] is False
        seq3_codes = {e["code"] for e in tamper_report["errors"] if e.get("seq") == 3}
        assert "PAYLOAD_SHA256_MISMATCH" in seq3_codes
        assert "ENTRY_HASH_MISMATCH" in seq3_codes

        # CLI must also exit non-zero and pinpoint seq=3
        pub_file = _write_pub_key_temp(tmp_path, signer.get_public_key_pem())
        cli_env = dict(os.environ)
        cli_env["DATABASE_URL"] = scratch_url
        cli_env["CLAIMSATHI_DATABASE_URL"] = scratch_url
        cli_env["PYTHONPATH"] = str(BACKEND_DIR)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.ledger.verify",
                "--json",
                "--require-worm-anchor",
                "--public-key-path",
                str(pub_file),
                "--anchor-prefix",
                anchor_prefix,
            ],
            cwd=str(BACKEND_DIR),
            env=cli_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 1
        cli_out = json.loads(proc.stdout)
        assert cli_out["passed"] is False
        assert any(e.get("seq") == 3 for e in cli_out["errors"])


@pytest.mark.asyncio
async def test_dba_delete_middle_row_detected_at_exact_seq():
    """Superuser deleting middle row seq=3 is caught with SEQ_GAP_DETECTED at seq=3."""
    async with _isolated_ledger_env() as (scratch_url, anchor_prefix, signer):
        await _seed_chain(5)
        await sign_and_anchor_ledger_head(signer=signer, anchor_prefix=anchor_prefix)

        with psycopg.connect(scratch_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE evidence_ledger DISABLE TRIGGER trg_block_evidence_ledger_mutation;")
                cur.execute("DELETE FROM evidence_ledger WHERE seq = 3;")
                cur.execute("ALTER TABLE evidence_ledger ENABLE TRIGGER trg_block_evidence_ledger_mutation;")

        report = await verify_ledger(
            public_key_pem=signer.get_public_key_pem(),
            require_worm_anchor=True,
            anchor_prefix=anchor_prefix,
        )
        assert report["passed"] is False
        assert any(e["code"] == "SEQ_GAP_DETECTED" and e["seq"] == 3 for e in report["errors"])
        assert any(e["code"] == "WORM_ANCHOR_HASH_MISMATCH" and e["seq"] == 3 for e in report["errors"]) or any(
            e["code"] == "PREV_HASH_MISMATCH" and e["seq"] == 4 for e in report["errors"]
        )


@pytest.mark.asyncio
async def test_dba_insert_rogue_row_detected_at_exact_seq():
    """Superuser inserting an unlinked rogue row at seq=6 is pinpointed exactly."""
    async with _isolated_ledger_env() as (scratch_url, anchor_prefix, signer):
        await _seed_chain(5)
        await sign_and_anchor_ledger_head(signer=signer, anchor_prefix=anchor_prefix)

        with psycopg.connect(scratch_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO evidence_ledger (
                        seq, entry_id, organisation_id, claim_id, event_type, actor_id,
                        payload_canonical_json, payload_sha256, prev_entry_hash, entry_hash
                    ) VALUES (
                        6, %s, 'ORG-DEFAULT', NULL, 'manual_override', 'ROGUE-DBA',
                        '{"evil":true}'::jsonb, %s, %s, %s
                    );
                    """,
                    (str(uuid4()), "a" * 64, "b" * 64, "c" * 64),
                )

        report = await verify_ledger(
            public_key_pem=signer.get_public_key_pem(),
            require_worm_anchor=True,
            anchor_prefix=anchor_prefix,
        )
        assert report["passed"] is False
        seq6_codes = {e["code"] for e in report["errors"] if e.get("seq") == 6}
        assert "PREV_HASH_MISMATCH" in seq6_codes
        assert "PAYLOAD_SHA256_MISMATCH" in seq6_codes
        assert "ENTRY_HASH_MISMATCH" in seq6_codes


@pytest.mark.asyncio
async def test_dba_truncate_trailing_rows_caught_by_worm_signed_head():
    """Truncating trailing DB rows below WORM S3 anchor triggers HEAD_TRUNCATED_BELOW_WORM_ANCHOR."""
    async with _isolated_ledger_env() as (scratch_url, anchor_prefix, signer):
        await _seed_chain(5)
        head = await sign_and_anchor_ledger_head(signer=signer, anchor_prefix=anchor_prefix)
        assert head is not None and head["head_seq"] == 5

        # DBA wipes trailing DB rows (and matching DB head row) to simulate rollback to seq=3
        with psycopg.connect(scratch_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("ALTER TABLE evidence_ledger_heads DISABLE TRIGGER trg_block_evidence_ledger_heads_mutation;")
                cur.execute("DELETE FROM evidence_ledger_heads WHERE head_seq > 3;")
                cur.execute("ALTER TABLE evidence_ledger_heads ENABLE TRIGGER trg_block_evidence_ledger_heads_mutation;")
                cur.execute("ALTER TABLE evidence_ledger DISABLE TRIGGER trg_block_evidence_ledger_mutation;")
                cur.execute("DELETE FROM evidence_ledger WHERE seq > 3;")
                cur.execute("ALTER TABLE evidence_ledger ENABLE TRIGGER trg_block_evidence_ledger_mutation;")

        report = await verify_ledger(
            public_key_pem=signer.get_public_key_pem(),
            require_worm_anchor=True,
            anchor_prefix=anchor_prefix,
        )
        assert report["passed"] is False
        assert any(
            e["code"] == "HEAD_TRUNCATED_BELOW_WORM_ANCHOR" and e["seq"] == 5 and e.get("actual_max_seq") == 3
            for e in report["errors"]
        )


@pytest.mark.asyncio
async def test_concurrent_writers_fork_free_and_dossier_worm_anchor_integration(tmp_path: Path):
    """Concurrent appends are fork-free via advisory lock, and dossier generation writes WORM head anchors."""
    await init_db()

    # 10 concurrent writers must produce strictly contiguous, fork-free entries
    results = await asyncio.gather(
        *[
            append_ledger_event(
                organisation_id="ORG-DEFAULT",
                claim_id=None,
                event_type="evidence_captured",
                actor_id="USR-100001",
                payload={"concurrent_idx": i},
            )
            for i in range(10)
        ]
    )
    seqs = sorted(r["seq"] for r in results)
    assert seqs == list(range(seqs[0], seqs[0] + 10))

    # Generate a claim dossier via API and verify KMS-signed WORM head anchor is written
    hdrs = _headers("USR-100001", "claimant", "ORG-DEFAULT")
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        claim_resp = await client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": f"POL-LEDGER-{uuid4().hex[:6]}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-21",
                "vehicle_type": "car",
                "damage_description": "Ledger dossier anchor check",
                "transcript": "Ledger check.",
            },
        )
        assert claim_resp.status_code == 201
        claim_id = claim_resp.json()["id"]

        report_resp = await client.post(f"/api/claims/{claim_id}/report", headers=hdrs, json={})
        assert report_resp.status_code == 200
        body = report_resp.json()
        assert body["ledger_entry_seq"] >= 1
        assert body["ledger_head_seq"] >= body["ledger_entry_seq"]
        assert body["ledger_worm_s3_key"].startswith("anchors/")

        # Confirm anchor exists in WORM S3 originals bucket and cannot be deleted
        storage = get_storage_service()
        anchor_bytes = await storage.get_object_bytes(storage.originals_bucket, body["ledger_worm_s3_key"])
        assert len(anchor_bytes) > 50
        with pytest.raises(PermissionError, match="forbidden"):
            await storage.delete_derived_artifact(storage.originals_bucket, body["ledger_worm_s3_key"])

    # Full verification + CLI exit 0 on main session ledger
    signer = get_ledger_kms_signer()
    full_report = await verify_ledger(
        public_key_pem=signer.get_public_key_pem(),
        require_worm_anchor=True,
    )
    assert full_report["passed"] is True, f"Ledger verify failed: {full_report}"
    assert full_report["worm_anchors_verified"] >= 1
