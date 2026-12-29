"""Integration tests for Stage 5 S5.1: Multi-Org B2B Filer Workspace [S5.1][G-01].

Covers:
1. Self-serve org onboarding for two independent garages (Garage A & Garage B).
2. Staff invitation ('filer') and membership role/status update (PATCH).
3. Safe white-label branding validation (strict hex + rejects script/XSS/javascript: URLs).
4. On-behalf-of-customer claim creation -> invalid OTP rejected (401) -> valid OTP verified
   -> immutable `evidence_ledger` `consent_recorded` entry attributes BOTH `filer_user_id`
   AND customer `otp_reference`.
5. One-click `GET /api/claims/{claim_id}/export-bundle` returns valid ZIP with signed PDF/A-3B,
   `canonical_claim.json`, BSA Sec 63(4) PDF & JSON, and `manifest.json` with verified SHA-256 digests.
6. Strict cross-org isolation: Garage A's filer receives HTTP 403 attempting to access
   Garage B's org profile, staff list, claims table, on-behalf claim creation, or export-bundle.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.ledger import get_claim_ledger_events
from app.main import app


def _uniq(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:8]}"


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_b2b_filer_workspace_end_to_end_and_cross_org_isolation():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. Self-serve onboarding for Garage A and Garage B
        email_a_admin = f"{_uniq('admin-a')}@garagea.example"
        email_b_admin = f"{_uniq('admin-b')}@garageb.example"

        onboard_a = await client.post(
            "/api/v1/organisations/onboard",
            json={
                "org_name": f"Apex Motors {_uniq('A')}",
                "org_type": "garage",
                "admin_name": "Anita Sharma",
                "admin_email": email_a_admin,
                "admin_phone": "+919800001001",
                "password": "StrongPassword#2026A",
                "brand_primary_hex": "#0f766e",
                "support_footer_text": "Apex Motors Claims Desk",
            },
        )
        assert onboard_a.status_code == 201, onboard_a.text
        data_a = onboard_a.json()
        org_a_id = data_a["organisation"]["id"]
        token_a_admin = data_a["access_token"]
        assert data_a["user"]["role"] == "org_admin"
        assert data_a["user"]["org_id"] == org_a_id
        assert data_a["organisation"]["brand_primary_hex"] == "#0F766E"

        onboard_b = await client.post(
            "/api/v1/organisations/onboard",
            json={
                "org_name": f"Beta Auto {_uniq('B')}",
                "org_type": "garage",
                "admin_name": "Vikram Nair",
                "admin_email": email_b_admin,
                "admin_phone": "+919800002001",
                "password": "StrongPassword#2026B",
                "brand_primary_hex": "#1d4ed8",
                "support_footer_text": "Beta Auto Assistance",
            },
        )
        assert onboard_b.status_code == 201, onboard_b.text
        data_b = onboard_b.json()
        org_b_id = data_b["organisation"]["id"]
        token_b_admin = data_b["access_token"]
        assert org_a_id != org_b_id

        # 2. Invite a 'filer' staff member to Garage A and update membership
        filer_email = f"{_uniq('filer-a')}@garagea.example"
        invite_res = await client.post(
            f"/api/v1/organisations/{org_a_id}/staff",
            headers=_auth_header(token_a_admin),
            json={
                "name": "Ravi Filer",
                "email": filer_email,
                "phone": "+919800001002",
                "password": "FilerPassword#2026",
                "role": "filer",
            },
        )
        assert invite_res.status_code == 201, invite_res.text
        filer_a_id = invite_res.json()["user_id"]
        assert invite_res.json()["role"] == "filer"

        # Log in as the invited filer
        login_filer = await client.post(
            "/api/auth/login",
            json={"identifier": filer_email, "password": "FilerPassword#2026"},
        )
        assert login_filer.status_code == 200, login_filer.text
        token_a_filer = login_filer.json()["access_token"]
        assert login_filer.json()["user"]["role"] == "filer"
        assert login_filer.json()["user"]["org_id"] == org_a_id

        # Org admin can list staff and update membership role/status
        staff_list = await client.get(
            f"/api/v1/organisations/{org_a_id}/staff",
            headers=_auth_header(token_a_admin),
        )
        assert staff_list.status_code == 200, staff_list.text
        assert len(staff_list.json()["staff"]) == 2

        patch_member = await client.patch(
            f"/api/v1/organisations/{org_a_id}/memberships/{filer_a_id}",
            headers=_auth_header(token_a_admin),
            json={"role": "filer", "status": "active"},
        )
        assert patch_member.status_code == 200, patch_member.text
        assert patch_member.json()["status"] == "active"

        # 3. Safe white-label branding validation (valid passes, unsafe rejected)
        bad_hex = await client.patch(
            f"/api/v1/organisations/{org_a_id}/branding",
            headers=_auth_header(token_a_admin),
            json={"brand_primary_hex": "red; background:url(javascript:alert(1))"},
        )
        assert bad_hex.status_code == 400

        bad_logo = await client.patch(
            f"/api/v1/organisations/{org_a_id}/branding",
            headers=_auth_header(token_a_admin),
            json={"brand_logo_key": "javascript:alert(1)"},
        )
        assert bad_logo.status_code == 400

        good_brand = await client.patch(
            f"/api/v1/organisations/{org_a_id}/branding",
            headers=_auth_header(token_a_admin),
            json={
                "display_name": "<script>alert(1)</script>Apex Certified Garage",
                "brand_primary_hex": "#047857",
                "brand_logo_key": "brands/apex/logo.png",
                "support_footer_text": "24x7 Desk <b>Support</b>",
            },
        )
        assert good_brand.status_code == 200, good_brand.text
        branded = good_brand.json()
        assert branded["brand_primary_hex"] == "#047857"
        assert "<" not in branded["display_name"] and ">" not in branded["display_name"]
        assert "<" not in branded["support_footer_text"] and ">" not in branded["support_footer_text"]

        # Filer cannot mutate branding (org_admin / platform_admin only)
        filer_brand = await client.patch(
            f"/api/v1/organisations/{org_a_id}/branding",
            headers=_auth_header(token_a_filer),
            json={"brand_primary_hex": "#111111"},
        )
        assert filer_brand.status_code == 403

        # 4. On-behalf-of-customer claim creation & OTP consent ledger attribution
        ob_create = await client.post(
            f"/api/v1/organisations/{org_a_id}/claims/on-behalf",
            headers=_auth_header(token_a_filer),
            json={
                "customer_phone": "+919876543210",
                "customer_email": "owner@example.com",
                "policy_reference": f"POL-OB-{uuid4().hex[:6].upper()}",
                "insurer_name": "Bharat General Insurance",
                "incident_date": "2026-12-20",
                "incident_location": "Bengaluru Indiranagar",
                "vehicle_type": "four_wheeler",
                "vehicle_make_model": "Maruti Suzuki Baleno",
                "claimed_registration": "KA03AB1234",
                "damage_description": "Front bumper crack and left fender dent near traffic signal.",
                "language": "en-IN",
            },
        )
        assert ob_create.status_code == 201, ob_create.text
        ob_data = ob_create.json()
        ob_claim_id = ob_data["claim_id"]
        link_token = ob_data["link_token"]
        dev_otp = ob_data["dev_otp_code"]
        assert ob_data["consent_status"] == "awaiting_customer_otp_consent"
        assert ob_data["filer_user_id"] == filer_a_id

        # Invalid OTP rejected (401)
        bad_otp = await client.post(
            f"/api/v1/organisations/on-behalf/{ob_claim_id}/verify-otp",
            json={"link_token": link_token, "otp_code": "000000", "language": "en-IN"},
        )
        assert bad_otp.status_code == 401

        # Valid OTP verified -> ledger records consent attributed to BOTH filer & customer OTP
        good_otp = await client.post(
            f"/api/v1/organisations/on-behalf/{ob_claim_id}/verify-otp",
            json={"link_token": link_token, "otp_code": dev_otp, "language": "en-IN"},
        )
        assert good_otp.status_code == 200, good_otp.text
        consent_res = good_otp.json()
        assert consent_res["consent_status"] == "consented"
        assert consent_res["filer_user_id"] == filer_a_id
        assert consent_res["otp_reference"].startswith("OTP-")
        assert consent_res["ledger_entry_seq"] is not None

        ledger_events = await get_claim_ledger_events(ob_claim_id)
        consent_events = [e for e in ledger_events if e["event_type"] == "consent_recorded"]
        assert len(consent_events) == 1
        c_payload = consent_events[0]["payload_canonical_json"]
        assert c_payload["on_behalf_of_customer"] is True
        assert c_payload["filer_user_id"] == filer_a_id
        assert c_payload["otp_reference"] == consent_res["otp_reference"]
        assert consent_events[0]["actor_id"] == f"customer_otp:{consent_res['otp_reference']}"

        # Org claims table shows the claim with on_behalf consent_status='consented'
        claims_a = await client.get(
            f"/api/v1/organisations/{org_a_id}/claims",
            headers=_auth_header(token_a_filer),
        )
        assert claims_a.status_code == 200, claims_a.text
        claim_rows = claims_a.json()["claims"]
        matched = [r for r in claim_rows if r["claim_id"] == ob_claim_id]
        assert len(matched) == 1
        assert matched[0]["on_behalf"]["consent_status"] == "consented"
        assert matched[0]["triage_outcome"] in ("fast_track", "desk_review", "field_survey")

        # 5. One-click ZIP bundle export with SHA-256 manifest verification
        bundle_res = await client.get(
            f"/api/claims/{ob_claim_id}/export-bundle",
            headers=_auth_header(token_a_filer),
        )
        assert bundle_res.status_code == 200, bundle_res.text
        assert bundle_res.headers["content-type"].startswith("application/zip")
        zf = zipfile.ZipFile(io.BytesIO(bundle_res.content), "r")
        names = set(zf.namelist())
        assert "manifest.json" in names
        assert "canonical_claim.json" in names
        assert any(n.startswith("ClaimSathi_Dossier_") and n.endswith(".pdf") for n in names)
        assert any(n.startswith("BSA_Sec63_4_Certificate_Pack_") and n.endswith(".pdf") for n in names)
        assert any(n.startswith("BSA_Sec63_4_Hash_Report_") and n.endswith(".json") for n in names)

        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["claim_id"] == ob_claim_id
        assert manifest["organisation_id"] == org_a_id
        assert manifest["branding"]["brand_primary_hex"] == "#047857"
        for fname, expected_sha in manifest["files"].items():
            actual_bytes = zf.read(fname)
            assert hashlib.sha256(actual_bytes).hexdigest() == expected_sha
            if fname.endswith(".pdf"):
                assert actual_bytes.startswith(b"%PDF-")

        # 6. Cross-org isolation: Garage A filer MUST receive 403 on Garage B resources
        assert (
            await client.get(f"/api/v1/organisations/{org_b_id}", headers=_auth_header(token_a_filer))
        ).status_code == 403
        assert (
            await client.get(f"/api/v1/organisations/{org_b_id}/staff", headers=_auth_header(token_a_filer))
        ).status_code == 403
        assert (
            await client.get(f"/api/v1/organisations/{org_b_id}/claims", headers=_auth_header(token_a_filer))
        ).status_code == 403
        assert (
            await client.post(
                f"/api/v1/organisations/{org_b_id}/claims/on-behalf",
                headers=_auth_header(token_a_filer),
                json={
                    "customer_phone": "+919876543219",
                    "policy_reference": "POL-CROSS-ORG",
                    "incident_date": "2026-12-20",
                    "incident_location": "Mumbai",
                    "vehicle_type": "two_wheeler",
                    "damage_description": "Mirror crack",
                },
            )
        ).status_code == 403

        # Garage B admin MUST receive 403 trying to export Garage A's claim bundle
        assert (
            await client.get(
                f"/api/claims/{ob_claim_id}/export-bundle",
                headers=_auth_header(token_b_admin),
            )
        ).status_code == 403
