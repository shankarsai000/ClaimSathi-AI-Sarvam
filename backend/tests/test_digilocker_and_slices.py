"""Stage 4 Prompt 4.4 verification suite [S4.8][S4.9][G-18][G-02].

Covers:
1. DigiLocker `consent_given` contract path (OAuth2/PKCE, pulls mocked RVCR/DRVLC XML,
   persists masked summary w/ source="digilocker", fetched_at & consent_ledger_id,
   updates claim.insurer_adjuster_data.external_registry_checks, discards token).
2. DigiLocker `consent_denied` path (graceful OCR/manual fallback, no 500 error,
   ledger records `consent_withdrawn`).
3. DigiLocker `token_expired` path (clean retry prompt + ledger audit).
4. `FallbackDocumentVerifier` safe upload (valid PNG + empty file quarantine).
5. XML DOCTYPE/XXE rejection in `parse_rc_document`.
6. Multi-slice evaluator (`eval/harness/slicer.py`) + `eval/run_eval.py --mode smoke --slices`.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Dict

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.auth import create_access_token
from app.database import get_claim, get_db_conn, insert_claim
from app.integrations.digilocker import (
    DigiLockerClient,
    DigiLockerError,
    FallbackDocumentVerifier,
    get_digilocker_state_store,
    parse_rc_document,
)
from app.main import app
from app.models import ClaimRecord, ClaimStatus
from app.routes.registries import set_digilocker_client_override

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

transport = ASGITransport(app=app)

MOCK_RVCR_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Certificate>
  <reg_no>KA-01-MJ-4412</reg_no>
  <owner_name>Arjun Sharma</owner_name>
  <vehicle_class>LMV</vehicle_class>
  <maker_model>MARUTI SWIFT VXI</maker_model>
  <fuel_type>PETROL</fuel_type>
  <fitness_upto>2035-08-14</fitness_upto>
  <engine_no>K12MN987654</engine_no>
  <chassis_no>MA3EWB12S00123456</chassis_no>
</Certificate>"""

MOCK_DRVLC_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Certificate>
  <dl_number>KA0120190012345</dl_number>
  <holder_name>Arjun Sharma</holder_name>
  <vehicle_classes>MCWG,LMV</vehicle_classes>
  <valid_upto>2039-08-14</valid_upto>
  <status>ACTIVE</status>
</Certificate>"""


def _auth_headers(user_id: str = "USR-100001", role: str = "claimant", org_id: str = "ORG-DEFAULT") -> Dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name="Stage 4 User",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


def _make_mock_digilocker_client(*, expire_token: bool = False) -> DigiLockerClient:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/token"):
            if expire_token:
                return httpx.Response(
                    400,
                    json={"error": "invalid_grant", "error_description": "Authorization code expired"},
                )
            return httpx.Response(200, json={"access_token": "ephemeral-secret-tok-12345", "token_type": "Bearer"})
        if url.endswith("/RVCR"):
            assert request.headers.get("Authorization") == "Bearer ephemeral-secret-tok-12345"
            return httpx.Response(200, text=MOCK_RVCR_XML, headers={"content-type": "application/xml"})
        if url.endswith("/DRVLC"):
            assert request.headers.get("Authorization") == "Bearer ephemeral-secret-tok-12345"
            return httpx.Response(200, text=MOCK_DRVLC_XML, headers={"content-type": "application/xml"})
        return httpx.Response(404)

    return DigiLockerClient(
        client_id="test-digilocker-client-id",
        client_secret="test-digilocker-secret",
        authorize_url="https://digilocker.test/authorize",
        token_url="https://digilocker.test/token",
        issued_files_url="https://digilocker.test/issued",
        redirect_uri="http://localhost:8080/api/v1/registries/digilocker/callback",
        state_store=get_digilocker_state_store(),
        transport=httpx.MockTransport(handler),
    )


async def _make_test_claim(claim_id: str) -> ClaimRecord:
    return await insert_claim(
        ClaimRecord(
            id=claim_id,
            customer_id="USR-100001",
            organisation_id="ORG-DEFAULT",
            policy_reference=f"POL-{claim_id}",
            insurer_name="Sample Insurer",
            policy_type="Comprehensive",
            incident_date="2026-12-20",
            incident_location="Bengaluru",
            vehicle_type="car",
            vehicle_make_model="Maruti Suzuki Swift",
            damage_description="Front bumper dent",
            transcript="Front bumper dent in Bengaluru.",
            people_involved="1",
            injuries_reported="none",
            status=ClaimStatus.DRAFT,
        )
    )


@pytest.mark.asyncio
async def test_digilocker_consent_given_populates_rc_and_dl() -> None:
    claim = await _make_test_claim("CS-DL-GIVEN-01")
    get_digilocker_state_store().clear()
    set_digilocker_client_override(_make_mock_digilocker_client(expire_token=False))
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            auth_resp = await client.get(
                f"/api/v1/registries/digilocker/authorize?claim_id={claim.id}&consent_granted=true",
                headers=_auth_headers(),
            )
            assert auth_resp.status_code == 200, auth_resp.text
            auth_data = auth_resp.json()
            assert auth_data["status"] == "authorization_required"
            assert auth_data["code_challenge_method"] == "S256"
            assert auth_data["consent_ledger_id"]
            state = auth_data["state"]

            cb_resp = await client.get(
                f"/api/v1/registries/digilocker/callback?state={state}&code=mock-auth-code-001",
                headers=_auth_headers(),
            )
            assert cb_resp.status_code == 200, cb_resp.text
            cb = cb_resp.json()
            assert cb["status"] == "consent_given"
            assert cb["source"] == "digilocker"
            assert cb["consent_ledger_id"] == auth_data["consent_ledger_id"]
            assert len(cb["documents"]) == 2
            doc_types = {d["doc_type"] for d in cb["documents"]}
            assert doc_types == {"RVCR", "DRVLC"}
            # Ephemeral token must NEVER leak into response
            assert "ephemeral-secret-tok-12345" not in json.dumps(cb)

            # Verify claim.insurer_adjuster_data.external_registry_checks updated
            updated = await get_claim(claim.id)
            assert updated is not None
            erc = updated.insurer_adjuster_data.external_registry_checks
            assert erc.vahan_status == "verified_digilocker"
            assert erc.sarathi_dl_status == "verified_digilocker"
            assert erc.rc_verification is not None and erc.rc_verification["source"] == "digilocker"
            assert erc.dl_verification is not None and erc.dl_verification["source"] == "digilocker"

            # Verify normalized table endpoint
            list_resp = await client.get(f"/api/v1/registries/{claim.id}", headers=_auth_headers())
            assert list_resp.status_code == 200
            assert list_resp.json()["count"] == 2
    finally:
        set_digilocker_client_override(None)


@pytest.mark.asyncio
async def test_digilocker_consent_denied_graceful_ocr_fallback() -> None:
    claim = await _make_test_claim("CS-DL-DENIED-01")
    get_digilocker_state_store().clear()
    set_digilocker_client_override(_make_mock_digilocker_client(expire_token=False))
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. User declines upfront
            deny_resp = await client.get(
                f"/api/v1/registries/digilocker/authorize?claim_id={claim.id}&consent_granted=false",
                headers=_auth_headers(),
            )
            assert deny_resp.status_code == 200
            deny_data = deny_resp.json()
            assert deny_data["status"] == "consent_denied"
            assert deny_data["fallback_required"] is True

            # 2. User also denies on OAuth callback
            auth_resp = await client.get(
                f"/api/v1/registries/digilocker/authorize?claim_id={claim.id}&consent_granted=true",
                headers=_auth_headers(),
            )
            state = auth_resp.json()["state"]
            cb_resp = await client.get(
                f"/api/v1/registries/digilocker/callback?state={state}&error=access_denied",
                headers=_auth_headers(),
            )
            assert cb_resp.status_code == 200
            cb_data = cb_resp.json()
            assert cb_data["status"] == "consent_denied"
            assert cb_data["fallback_required"] is True

            # 3. Graceful OCR/manual fallback image upload succeeds
            buf = io.BytesIO()
            Image.new("RGB", (320, 200), (245, 245, 245)).save(buf, format="PNG")
            fb_resp = await client.post(
                "/api/v1/registries/fallback-upload",
                headers=_auth_headers(),
                data={"claim_id": claim.id, "doc_type": "RVCR", "manual_number": "KA-01-MJ-4412"},
                files={"file": ("rc_copy.png", buf.getvalue(), "image/png")},
            )
            assert fb_resp.status_code == 200, fb_resp.text
            fb = fb_resp.json()
            assert fb["doc_type"] == "RVCR"
            assert fb["source"] in ("ocr", "manual")
            assert fb["quarantine_required"] is False
    finally:
        set_digilocker_client_override(None)


@pytest.mark.asyncio
async def test_digilocker_token_expired_prompts_retry_and_audits_ledger() -> None:
    claim = await _make_test_claim("CS-DL-EXP-01")
    get_digilocker_state_store().clear()
    set_digilocker_client_override(_make_mock_digilocker_client(expire_token=True))
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            auth_resp = await client.get(
                f"/api/v1/registries/digilocker/authorize?claim_id={claim.id}&consent_granted=true",
                headers=_auth_headers(),
            )
            state = auth_resp.json()["state"]
            cb_resp = await client.get(
                f"/api/v1/registries/digilocker/callback?state={state}&code=expired-code",
                headers=_auth_headers(),
            )
            assert cb_resp.status_code == 200
            data = cb_resp.json()
            assert data["status"] == "token_expired"
            assert data["retry_required"] is True
            assert data["fallback_required"] is True
            assert data["ledger_entry_seq"] is not None

        async with get_db_conn() as conn:
            cnt = await conn.fetchval(
                "SELECT COUNT(*) FROM evidence_ledger WHERE claim_id = $1 AND event_type = 'consent_withdrawn'",
                claim.id,
            )
        assert cnt >= 1
    finally:
        set_digilocker_client_override(None)


def test_digilocker_xml_xxe_rejected_and_empty_fallback_quarantined() -> None:
    with pytest.raises(DigiLockerError, match="DOCTYPE"):
        parse_rc_document('<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><Certificate/>')

    verifier = FallbackDocumentVerifier()
    res = verifier.verify_upload(file_bytes=b"", filename="empty.jpg", doc_type="DRVLC")
    assert res["quarantine_required"] is True
    assert res["error_code"] == "EMPTY_DOCUMENT_FILE"


def test_eval_cli_smoke_slices_outputs_slice_report(tmp_path: Path) -> None:
    out_dir = tmp_path / "slice_eval"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "eval" / "run_eval.py"),
            "--mode",
            "smoke",
            "--slices",
            "--enforce-gates",
            "--output-dir",
            str(out_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    slice_md = out_dir / "slice_report.md"
    assert slice_md.exists(), "Expected slice_report.md to be written"
    text = slice_md.read_text(encoding="utf-8")
    assert "language" in text
    assert "vehicle_type" in text
    assert "phone_class" in text
    assert "lighting" in text
    assert "PASS" in text
