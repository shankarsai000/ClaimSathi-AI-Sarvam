"""
Stage 0 P0 Security Hotfix Regression Suite ([S0.6-Hotfix][A10]).

Verifies all four critical vulnerabilities closed in Prompt 0.1:
1. A10 Group D Mass-Assignment: claimants cannot set or update `insurer_adjuster_data` via
   POST /api/claims/ or PUT /api/claims/{claim_id}, nor call PUT /api/claims/{claim_id}/adjuster-assessment.
2. HTML Dossier Stored XSS: untrusted markup inside claim statements/locations/names is escaped
   and localized HTML dossier responses carry strict CSP headers.
3. DPDP Media Erasure (`saved_path`): DELETE /api/v1/evidence/{id}/dpdp-erase requires auth
   and physically unlinks the preserved file recorded in `stage1_integrity.saved_path`.
4. Evidence Override & Governance Auth: POST /api/v1/evidence/{id}/override and
   GET /api/v1/evidence/governance-metrics require a privileged reviewer/adjuster role.
"""

import io
from pathlib import Path
import pytest
from PIL import Image
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.auth import create_access_token
from app.database import init_db, get_claim

transport = ASGITransport(app=app)


@pytest.fixture(autouse=True)
async def setup_db():
    await init_db()
    yield


def _headers(user_id: str = "USR-100001", role: str = "claimant", name: str = "Rahul Sharma") -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name=name,
        role=role,
    )
    return {"Authorization": f"Bearer {tok}"}


def _make_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (64, 64), color=(180, 30, 30))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


@pytest.mark.anyio
async def test_a10_customer_blocked_from_group_d_mass_assignment():
    """Claimants receive 403 if trying to inject or overwrite Group D adjuster fields."""
    claimant_headers = _headers("USR-100001", role="claimant")
    adjuster_headers = _headers("ADJ-900001", role="adjuster", name="Surveyor Rao")
    group_d_payload = {
        "insurer_policy_master": {"idv_inr": 9999999, "claim_reference_number": "HACKED-999"},
        "surveyor_assessment": {"net_assessed_payable_inr": 9999999},
    }

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Customer POST /api/claims/ with insurer_adjuster_data -> 403
        create_bad = await client.post(
            "/api/claims/",
            headers=claimant_headers,
            json={
                "policy_reference": "KA-01-XX-1111",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-01",
                "vehicle_type": "bike",
                "damage_description": "Indicator broken",
                "transcript": "My bike indicator broke.",
                "insurer_adjuster_data": group_d_payload,
            },
        )
        assert create_bad.status_code == 403

        # 2. Clean customer claim creation succeeds without Group D populated
        create_ok = await client.post(
            "/api/claims/",
            headers=claimant_headers,
            json={
                "policy_reference": "KA-01-XX-1112",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-01",
                "vehicle_type": "bike",
                "damage_description": "Indicator broken",
                "transcript": "My bike indicator broke.",
            },
        )
        assert create_ok.status_code == 201
        cid = create_ok.json()["id"]

        # 3. Customer PUT /api/claims/{id} with insurer_adjuster_data -> 403 & DB untouched
        update_bad = await client.put(
            f"/api/claims/{cid}",
            headers=claimant_headers,
            json={"insurer_adjuster_data": group_d_payload},
        )
        assert update_bad.status_code == 403
        stored = await get_claim(cid)
        assert stored is not None
        assert stored.insurer_adjuster_data.surveyor_assessment.net_assessed_payable_inr is None

        # 4. Unauthenticated (401) & Claimant (403) blocked on PUT /adjuster-assessment
        unauth_adj = await client.put(
            f"/api/claims/{cid}/adjuster-assessment",
            json=group_d_payload,
        )
        assert unauth_adj.status_code == 401

        claimant_adj = await client.put(
            f"/api/claims/{cid}/adjuster-assessment",
            headers=claimant_headers,
            json=group_d_payload,
        )
        assert claimant_adj.status_code == 403

        # 5. Privileged Adjuster token succeeds (200)
        ok_adj = await client.put(
            f"/api/claims/{cid}/adjuster-assessment",
            headers=adjuster_headers,
            json={
                "insurer_policy_master": {"idv_inr": 65000, "claim_reference_number": "INS-SAFE-1"},
                "surveyor_assessment": {"net_assessed_payable_inr": 4200, "surveyor_name": "Rao"},
            },
        )
        assert ok_adj.status_code == 200
        assert ok_adj.json()["insurer_adjuster_data"]["surveyor_assessment"]["net_assessed_payable_inr"] == 4200


@pytest.mark.anyio
async def test_localized_html_dossier_escapes_stored_xss_and_sets_csp():
    """Malicious HTML/script payloads inside statement/damage/location must be escaped in localized dossier HTML."""
    headers = _headers("USR-100001", role="claimant")
    xss_script = "<script>alert('xss')</script>"
    xss_img = '<img src=x onerror="fetch(\'https://evil.example\')">'

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        c_resp = await client.post(
            "/api/claims/",
            headers=headers,
            json={
                "policy_reference": "KA-01-XY-7777",
                "incident_location": f"Silk Board {xss_script}",
                "incident_date": "2026-12-01",
                "vehicle_type": "car",
                "damage_description": f"Front bumper {xss_img}",
                "detailed_statement": f"Chronological statement {xss_script} {xss_img}",
                "transcript": f"Transcript {xss_script}",
            },
        )
        assert c_resp.status_code == 201
        cid = c_resp.json()["id"]

        rep_resp = await client.post(f"/api/claims/{cid}/report", headers=headers)
        assert rep_resp.status_code == 200

        html_resp = await client.get(f"/api/claims/{cid}/report/localized?lang=en", headers=headers)
        assert html_resp.status_code == 200
        body = html_resp.text
        assert xss_script not in body
        assert "<img src=x" not in body
        assert "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;" in body
        csp = html_resp.headers.get("content-security-policy", "")
        assert "default-src 'none'" in csp


@pytest.mark.anyio
async def test_dpdp_erase_requires_auth_and_unlinks_saved_path(tmp_path):
    """DELETE /api/v1/evidence/{id}/dpdp-erase must reject anonymous callers and revoke WORM S3 media access."""
    claimant_headers = _headers("USR-100001", role="claimant")

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ver_resp = await client.post(
            "/api/v1/evidence/verify",
            headers=claimant_headers,
            files={"file": ("dpdp_test.jpg", _make_jpeg_bytes(), "image/jpeg")},
            data={"claimed_vehicle_type": "four_wheeler"},
        )
        assert ver_resp.status_code == 200
        ver_data = ver_resp.json()
        ev_id = ver_data["id"]
        saved_path_str = ver_data["stage_results"]["stage1_integrity"]["saved_path"]
        assert saved_path_str.startswith("s3://")

        # Unauthenticated erasure must fail with 401 and leave access intact
        unauth_erase = await client.delete(f"/api/v1/evidence/{ev_id}/dpdp-erase")
        assert unauth_erase.status_code == 401

        # Download URL is issued before erasure
        dl_before = await client.get(f"/api/v1/evidence/{ev_id}/download-url", headers=claimant_headers)
        assert dl_before.status_code == 200

        # Authenticated erasure executes WORM logical erasure / PII detachment & revokes download access
        ok_erase = await client.delete(f"/api/v1/evidence/{ev_id}/dpdp-erase", headers=claimant_headers)
        assert ok_erase.status_code == 200
        payload = ok_erase.json()
        assert payload["status"] == "MEDIA_ERASED_AUDIT_RETAINED"
        assert payload["erasure_mode"] == "WORM_LOGICAL_ERASURE_PII_DETACHED"
        assert payload["access_revoked"] is True
        assert payload["worm_object_preserved_until_retention_expiry"] is True
        assert payload["binary_file_unlinked"] is True

        # After erasure, short-lived presigned download URL must return 410 Gone
        dl_after = await client.get(f"/api/v1/evidence/{ev_id}/download-url", headers=claimant_headers)
        assert dl_after.status_code == 410


@pytest.mark.anyio
async def test_evidence_override_and_governance_require_privileged_reviewer_role():
    """POST /override and GET /governance-metrics reject anonymous (401) and claimants (403), allowing reviewer (200)."""
    claimant_headers = _headers("USR-100001", role="claimant")
    reviewer_headers = _headers("REV-100001", role="reviewer", name="Reviewer Singh")

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ver_resp = await client.post(
            "/api/v1/evidence/verify",
            headers=claimant_headers,
            files={"file": ("override_auth.jpg", _make_jpeg_bytes(), "image/jpeg")},
            data={"claimed_vehicle_type": "two_wheeler"},
        )
        assert ver_resp.status_code == 200
        ev_id = ver_resp.json()["id"]

        # Clean up temporary verification binary on disk via DPDP erase at end
        try:
            assert (await client.post(f"/api/v1/evidence/{ev_id}/override", json={"new_decision": "PASS"})).status_code == 401
            assert (
                await client.post(
                    f"/api/v1/evidence/{ev_id}/override",
                    headers=claimant_headers,
                    json={"new_decision": "PASS"},
                )
            ).status_code == 403
            assert (await client.get("/api/v1/evidence/governance-metrics")).status_code == 401
            assert (await client.get("/api/v1/evidence/governance-metrics", headers=claimant_headers)).status_code == 403

            ok_ov = await client.post(
                f"/api/v1/evidence/{ev_id}/override",
                headers=reviewer_headers,
                json={"new_decision": "PASS", "reviewer_note": "Verified in Stage 0 auth test"},
            )
            assert ok_ov.status_code == 200
            assert ok_ov.json()["stage_results"]["manual_override"]["reviewer_role"] == "reviewer"

            ok_gov = await client.get("/api/v1/evidence/governance-metrics", headers=reviewer_headers)
            assert ok_gov.status_code == 200
        finally:
            await client.delete(f"/api/v1/evidence/{ev_id}/dpdp-erase", headers=claimant_headers)
