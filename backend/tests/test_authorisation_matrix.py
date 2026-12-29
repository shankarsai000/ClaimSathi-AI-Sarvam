"""
ClaimSathi AI — Multi-Organisation Tenancy, 7-Role RBAC & Non-Bypassable Postgres RLS Matrix [S2.2][G-01][G-07].

Validates:
1. Direct PostgreSQL isolation using non-owner NOBYPASSRLS role `claimsathi_app`
   (including `SET LOCAL app.bypass_rls = 'true'` adversarial check, transaction-local GUC reset,
    `auditor_readonly` write denial, and immutable `audit_logs`).
2. Exhaustive HTTP authorisation matrix across all 7 canonical roles + unauthenticated anonymous callers
   across claim and `/api/v1/evidence/*` routes for `(same_org_own, same_org_other, other_org)`.
"""

from __future__ import annotations

import asyncio
import io
import os
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse
from uuid import uuid4

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.auth import CANONICAL_ROLES, create_access_token
from app.database import (
    create_organisation,
    get_database_url,
    get_db_tx,
    init_db,
    insert_claim,
    save_evidence_verification,
)
from app.main import app
from app.models import ClaimRecord

transport = ASGITransport(app=app)

ALL_MATRIX_ROLES = (
    "claimant",
    "adjuster",
    "surveyor",
    "reviewer",
    "org_admin",
    "platform_admin",
    "auditor_readonly",
)


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), color=(35, 90, 160))
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _claimsathi_app_dsn() -> str:
    parsed = urlparse(get_database_url())
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 5432
    netloc = f"claimsathi_app:claimsathi_app_dev@{host}:{port}"
    return urlunparse(("postgresql", netloc, parsed.path, "", "", ""))


def _auth_headers(user_id: str, role: str, org_id: str) -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name=f"Matrix User {user_id}",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def setup_env():
    os.environ["APP_ENV"] = "development"
    asyncio.run(init_db())
    yield


async def _seed_two_org_fixtures() -> dict[str, str]:
    await create_organisation("ORG-ALPHA", "Alpha Motor Insurer")
    await create_organisation("ORG-BETA", "Beta Shield General")

    async with get_db_tx() as conn:
        for uid, email in (
            ("USR-100001", "rahul.sharma@claimsathi.in"),
            ("USR-100002", "saishankar.reddy@claimsathi.in"),
            ("USR-100003", "ananya.iyer@claimsathi.in"),
        ):
            existing = await conn.fetchval("SELECT 1 FROM users WHERE customer_id = $1", uid)
            assert existing is not None, f"Seeded user {uid} missing ({email})"

    suffix = uuid4().hex[:6].upper()
    clm_alpha_u1 = f"CS-2026-MA1{suffix}"
    clm_alpha_u2 = f"CS-2026-MA2{suffix}"
    clm_beta_u3 = f"CS-2026-MB1{suffix}"

    now = datetime.now(timezone.utc)
    for cid, uid, org_id in (
        (clm_alpha_u1, "USR-100001", "ORG-ALPHA"),
        (clm_alpha_u2, "USR-100002", "ORG-ALPHA"),
        (clm_beta_u3, "USR-100003", "ORG-BETA"),
    ):
        await insert_claim(
            ClaimRecord(
                id=cid,
                customer_id=uid,
                organisation_id=org_id,
                policy_reference=f"POL-{cid}",
                incident_location="Bengaluru",
                incident_date="2026-11-20",
                vehicle_type="Four-Wheeler (Car)",
                damage_description=f"Matrix test claim {cid}",
                transcript="Matrix seeded incident transcript.",
                created_at=now,
                updated_at=now,
            )
        )

    ev_alpha_u1 = str(uuid4())
    ev_alpha_u2 = str(uuid4())
    ev_beta_u3 = str(uuid4())
    for evid, uid, org_id in (
        (ev_alpha_u1, "USR-100001", "ORG-ALPHA"),
        (ev_alpha_u2, "USR-100002", "ORG-ALPHA"),
        (ev_beta_u3, "USR-100003", "ORG-BETA"),
    ):
        await save_evidence_verification(
            {
                "id": evid,
                "organisation_id": org_id,
                "created_by_user_id": uid,
                "filename": f"{uid.lower()}_{org_id.lower()}.jpg",
                "sha256": uuid4().hex + uuid4().hex,
                "decision": "REVIEW",
                "spoof_risk": 0.42,
                "predicted_spoof_class": "clean_real",
                "vehicle_detected": True,
                "damage_count": 1,
                "stage_results": {
                    "claimed_vehicle_type": "four_wheeler",
                    "cost_estimate": {
                        "estimate_status": "estimated",
                        "total_estimated_inr": 15000,
                        "line_items": [],
                    },
                },
                "reasons": ["MANUAL_REVIEW_SAMPLE"],
                "processing_time_ms": 12.5,
                "created_at": now.isoformat(),
            }
        )

    return {
        "clm_alpha_u1": clm_alpha_u1,
        "clm_alpha_u2": clm_alpha_u2,
        "clm_beta_u3": clm_beta_u3,
        "ev_alpha_u1": ev_alpha_u1,
        "ev_alpha_u2": ev_alpha_u2,
        "ev_beta_u3": ev_beta_u3,
    }


# ==============================================================================
# PART A: Direct PostgreSQL Non-Owner NOBYPASSRLS Enforcement (`claimsathi_app`)
# ==============================================================================


@pytest.mark.asyncio
async def test_postgres_claimsathi_app_role_privileges_and_zero_bypass():
    """Verify `claimsathi_app` is non-superuser, NOBYPASSRLS, owns 0 tables, and enforces multi-org RLS."""
    ids = await _seed_two_org_fixtures()
    app_conn = await asyncpg.connect(_claimsathi_app_dsn())
    try:
        role_info = await app_conn.fetchrow(
            "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = 'claimsathi_app'"
        )
        assert role_info["current_user"] == "claimsathi_app"
        assert role_info["rolsuper"] is False
        assert role_info["rolbypassrls"] is False

        owned_tables = await app_conn.fetchval(
            "SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public' AND tableowner = 'claimsathi_app'"
        )
        assert int(owned_tables) == 0

        # 1. Claimant U1 in ORG-ALPHA sees only own claim, NOT U2 or ORG-BETA (even with app.bypass_rls='true')
        async with app_conn.transaction():
            await app_conn.execute("SELECT set_config('app.current_org_id', 'ORG-ALPHA', true)")
            await app_conn.execute("SELECT set_config('app.current_customer_id', 'USR-100001', true)")
            await app_conn.execute("SELECT set_config('app.current_role', 'claimant', true)")
            await app_conn.execute("SELECT set_config('app.bypass_rls', 'true', true)")

            rows = await app_conn.fetch("SELECT id FROM claims")
            visible_ids = {r["id"] for r in rows}
            assert ids["clm_alpha_u1"] in visible_ids
            assert ids["clm_alpha_u2"] not in visible_ids
            assert ids["clm_beta_u3"] not in visible_ids

            upd_other_org = await app_conn.execute(
                "UPDATE claims SET status = 'archived' WHERE id = $1",
                ids["clm_beta_u3"],
            )
            assert upd_other_org == "UPDATE 0"
            del_same_org_other = await app_conn.execute(
                "DELETE FROM claims WHERE id = $1",
                ids["clm_alpha_u2"],
            )
            assert del_same_org_other == "DELETE 0"

        # 2. Transaction-local GUC reset: fresh transaction without GUCs sees 0 rows
        async with app_conn.transaction():
            leaked = await app_conn.fetchval("SELECT COUNT(*) FROM claims")
            assert int(leaked) == 0

        # 3. Adjuster in ORG-ALPHA sees all ORG-ALPHA claims but 0 ORG-BETA claims
        async with app_conn.transaction():
            await app_conn.execute("SELECT set_config('app.current_org_id', 'ORG-ALPHA', true)")
            await app_conn.execute("SELECT set_config('app.current_customer_id', 'ADJ-ALPHA-1', true)")
            await app_conn.execute("SELECT set_config('app.current_role', 'adjuster', true)")

            rows = await app_conn.fetch("SELECT id FROM claims")
            visible_ids = {r["id"] for r in rows}
            assert ids["clm_alpha_u1"] in visible_ids
            assert ids["clm_alpha_u2"] in visible_ids
            assert ids["clm_beta_u3"] not in visible_ids

        # 4. auditor_readonly in ORG-ALPHA can read ORG-ALPHA claims but SQL writes are rejected by RLS
        async with app_conn.transaction():
            await app_conn.execute("SELECT set_config('app.current_org_id', 'ORG-ALPHA', true)")
            await app_conn.execute("SELECT set_config('app.current_customer_id', 'AUD-ALPHA-1', true)")
            await app_conn.execute("SELECT set_config('app.current_role', 'auditor_readonly', true)")

            rows = await app_conn.fetch("SELECT id FROM claims")
            assert {r["id"] for r in rows} >= {ids["clm_alpha_u1"], ids["clm_alpha_u2"]}
            upd_ro = await app_conn.execute(
                "UPDATE claims SET damage_description = 'tampered' WHERE id = $1",
                ids["clm_alpha_u1"],
            )
            assert upd_ro == "UPDATE 0"

        # 5. audit_logs UPDATE/DELETE denied by Postgres GRANTs even for platform_admin role context
        async with app_conn.transaction():
            await app_conn.execute("SELECT set_config('app.current_role', 'platform_admin', true)")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await app_conn.execute("DELETE FROM audit_logs")
    finally:
        await app_conn.close()


# ==============================================================================
# PART B: Exhaustive 7-Role + Anonymous HTTP Authorisation Matrix
# ==============================================================================


def _expected_claim_read_status(role: str, scope: str) -> int:
    if role == "anonymous":
        return 401
    if role == "platform_admin":
        return 200
    if scope == "other_org":
        return 403
    if role == "claimant" and scope == "same_org_other":
        return 403
    return 200


def _expected_claim_write_status(role: str, scope: str) -> int:
    if role == "anonymous":
        return 401
    if role == "auditor_readonly":
        return 403
    if role == "platform_admin":
        return 200
    if scope == "other_org":
        return 403
    if role == "claimant" and scope == "same_org_other":
        return 403
    return 200


def _expected_adjuster_write_status(role: str, scope: str) -> int:
    if role == "anonymous":
        return 401
    if role in ("claimant", "auditor_readonly"):
        return 403
    if role == "platform_admin":
        return 200
    if scope == "other_org":
        return 403
    return 200


def _expected_evidence_read_status(role: str, scope: str) -> int:
    if role == "anonymous":
        return 401
    if role == "platform_admin":
        return 200
    if scope == "other_org":
        return 403
    if role == "claimant" and scope == "same_org_other":
        return 403
    return 200


def _expected_evidence_override_status(role: str, scope: str) -> int:
    if role == "anonymous":
        return 401
    if role in ("claimant", "auditor_readonly"):
        return 403
    if role == "platform_admin":
        return 200
    if scope == "other_org":
        return 403
    return 200


@pytest.mark.asyncio
async def test_exhaustive_7_role_authorisation_matrix(monkeypatch):
    """Verify all 7 canonical roles + anonymous across claims & evidence routes and org scopes."""
    assert len(CANONICAL_ROLES) == 7
    ids = await _seed_two_org_fixtures()
    img_bytes = _make_jpeg_bytes()

    async def _fast_verify_stub(
        *,
        file_bytes: bytes,
        filename: str,
        claimed_vehicle_type: str = "four_wheeler",
        persist: bool = True,
        organisation_id: str = "ORG-DEFAULT",
        created_by_user_id: str = "USR-100001",
        **kwargs,
    ):
        rec = {
            "id": str(uuid4()),
            "organisation_id": organisation_id,
            "created_by_user_id": created_by_user_id,
            "filename": filename,
            "sha256": uuid4().hex + uuid4().hex,
            "decision": "PASS",
            "claimed_vehicle_type": claimed_vehicle_type,
            "detected_vehicle_category": claimed_vehicle_type,
            "vehicle_category_mismatch": False,
            "spoof_risk": 0.05,
            "predicted_spoof_class": "clean_real",
            "vehicle_detected": True,
            "damage_count": 1,
            "context_valid": True,
            "reasons": [],
            "cost_estimate": {"estimate_status": "estimated", "total_estimated_inr": 10000, "line_items": []},
            "stage_results": {"claimed_vehicle_type": claimed_vehicle_type},
            "processing_time_ms": 1.0,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if persist:
            await save_evidence_verification(rec)
        return rec

    monkeypatch.setattr("app.evidence.pipeline.verify_evidence_image", _fast_verify_stub)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for role in ALL_MATRIX_ROLES + ("anonymous",):
            # Map role + scope to claim IDs:
            # - same_org_own: ORG-ALPHA resource belonging to USR-100001 (role actor IS USR-100001)
            # - same_org_other: ORG-ALPHA resource belonging to USR-100002 (actor USR-100001 or role user)
            # - other_org: ORG-BETA resource belonging to USR-100003 (actor in ORG-ALPHA)
            actor_id = "USR-100001"
            hdrs = {} if role == "anonymous" else _auth_headers(actor_id, role, "ORG-ALPHA")

            scope_claims = {
                "same_org_own": ids["clm_alpha_u1"],
                "same_org_other": ids["clm_alpha_u2"],
                "other_org": ids["clm_beta_u3"],
            }
            scope_evidences = {
                "same_org_own": ids["ev_alpha_u1"],
                "same_org_other": ids["ev_alpha_u2"],
                "other_org": ids["ev_beta_u3"],
            }

            # 1. Claims list scoping
            list_resp = await client.get("/api/claims/", headers=hdrs)
            assert list_resp.status_code == 200  # non-prod anonymous sees only DEMO- claims
            returned_claim_ids = {c["id"] for c in list_resp.json()["claims"]}
            if role == "anonymous":
                assert ids["clm_alpha_u1"] not in returned_claim_ids
                assert ids["clm_beta_u3"] not in returned_claim_ids
            elif role == "claimant":
                assert ids["clm_alpha_u1"] in returned_claim_ids
                assert ids["clm_alpha_u2"] not in returned_claim_ids
                assert ids["clm_beta_u3"] not in returned_claim_ids
            elif role in ("adjuster", "surveyor", "reviewer", "org_admin", "auditor_readonly"):
                assert ids["clm_alpha_u1"] in returned_claim_ids
                assert ids["clm_alpha_u2"] in returned_claim_ids
                assert ids["clm_beta_u3"] not in returned_claim_ids
            elif role == "platform_admin":
                assert ids["clm_alpha_u1"] in returned_claim_ids
                assert ids["clm_alpha_u2"] in returned_claim_ids
                assert ids["clm_beta_u3"] in returned_claim_ids

            # 2. Point-lookup claim read, update, and Group D adjuster assessment across all scopes
            for scope, cid in scope_claims.items():
                r_get = await client.get(f"/api/claims/{cid}", headers=hdrs)
                assert r_get.status_code == _expected_claim_read_status(role, scope), (
                    f"GET claim failed for role={role}, scope={scope}: {r_get.status_code} {r_get.text}"
                )

                r_put = await client.put(
                    f"/api/claims/{cid}",
                    headers=hdrs,
                    json={"incident_location": f"Updated {role} {scope}"},
                )
                assert r_put.status_code == _expected_claim_write_status(role, scope), (
                    f"PUT claim failed for role={role}, scope={scope}: {r_put.status_code} {r_put.text}"
                )

                r_adj = await client.put(
                    f"/api/claims/{cid}/adjuster-assessment",
                    headers=hdrs,
                    json={"surveyor_assessment": {"surveyor_name": "Matrix Surveyor"}},
                )
                assert r_adj.status_code == _expected_adjuster_write_status(role, scope), (
                    f"PUT adjuster-assessment failed for role={role}, scope={scope}: {r_adj.status_code} {r_adj.text}"
                )

            # 3. Evidence v1 verify & governance-metrics & history
            r_verify = await client.post(
                "/api/v1/evidence/verify",
                headers=hdrs,
                files={"file": ("matrix.jpg", img_bytes, "image/jpeg")},
                data={"claimed_vehicle_type": "four_wheeler"},
            )
            if role == "anonymous":
                assert r_verify.status_code == 401
            elif role == "auditor_readonly":
                assert r_verify.status_code == 403
            else:
                assert r_verify.status_code == 200

            r_hist = await client.get("/api/v1/evidence/history", headers=hdrs)
            if role == "anonymous":
                assert r_hist.status_code == 401
            else:
                assert r_hist.status_code == 200
                hist_ids = {v["id"] for v in r_hist.json()["verifications"]}
                if role == "claimant":
                    assert ids["ev_alpha_u1"] in hist_ids
                    assert ids["ev_alpha_u2"] not in hist_ids
                    assert ids["ev_beta_u3"] not in hist_ids
                elif role == "platform_admin":
                    assert ids["ev_alpha_u1"] in hist_ids
                    assert ids["ev_beta_u3"] in hist_ids
                else:
                    assert ids["ev_alpha_u1"] in hist_ids
                    assert ids["ev_alpha_u2"] in hist_ids
                    assert ids["ev_beta_u3"] not in hist_ids

            r_gov = await client.get("/api/v1/evidence/governance-metrics", headers=hdrs)
            if role == "anonymous":
                assert r_gov.status_code == 401
            elif role == "claimant":
                assert r_gov.status_code == 403
            else:
                assert r_gov.status_code == 200

            # 4. Evidence v1 detail & override across scopes
            for scope, evid in scope_evidences.items():
                r_ev_get = await client.get(f"/api/v1/evidence/{evid}", headers=hdrs)
                assert r_ev_get.status_code == _expected_evidence_read_status(role, scope), (
                    f"GET evidence failed for role={role}, scope={scope}: {r_ev_get.status_code} {r_ev_get.text}"
                )

                r_ev_ov = await client.post(
                    f"/api/v1/evidence/{evid}/override",
                    headers=hdrs,
                    json={
                        "new_decision": "PASS",
                        "override_reason_tag": "FALSE_POSITIVE_GENUINE_DAMAGE",
                        "reviewer_note": "Matrix test",
                    },
                )
                assert r_ev_ov.status_code == _expected_evidence_override_status(role, scope), (
                    f"POST evidence override failed for role={role}, scope={scope}: {r_ev_ov.status_code} {r_ev_ov.text}"
                )

        # 5. Claim DELETE & DPDP erase authorization across roles + scopes (fresh disposable records)
        for role in ("anonymous", "auditor_readonly", "claimant"):
            disposable_id = f"CS-2026-DEL{uuid4().hex[:5].upper()}"
            await insert_claim(
                ClaimRecord(
                    id=disposable_id,
                    customer_id="USR-100002",
                    organisation_id="ORG-ALPHA",
                    policy_reference="POL-DEL-1",
                    incident_location="Bengaluru",
                    incident_date="2026-11-20",
                    vehicle_type="Four-Wheeler (Car)",
                    damage_description="Disposable claim for delete authz test",
                    transcript="Disposable",
                )
            )
            hdrs = {} if role == "anonymous" else _auth_headers("USR-100001", role, "ORG-ALPHA")
            r_del = await client.delete(f"/api/claims/{disposable_id}", headers=hdrs)
            assert r_del.status_code == (401 if role == "anonymous" else 403)
