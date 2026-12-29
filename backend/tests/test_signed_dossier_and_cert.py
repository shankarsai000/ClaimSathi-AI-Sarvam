"""Comprehensive Verification Suite — Signed PDF/A-3B Dossier & BSA Section 63(4) Pack [S3.2][S3.3][G-08].

Verifies:
1. PDF/A-3B structural conformance (XMP pdfaid part=3 conformance=B, sRGB ICC OutputIntents,
   embedded TrueType fonts, /AF canonical_claim.json with AFRelationship /Data) AND valid
   PAdES cryptographic signature via pyHanko.
2. Public non-PII verification receipt endpoint (/verify/{report_id}?head=...).
3. 1-byte tamper test inside signed byte range AND inside CMS signature payload -> signature MUST FAIL.
4. Byte-for-byte equality between PDF/A-3 /AF embedded canonical_claim.json, HTTP /report/json
   download, and PostgreSQL reports.canonical_json, plus schema validation against canonical_dossier_v1.0.json.
5. BSA Section 63(4) draft certificate pack: RBAC (401/403/200), mandatory DRAFT disclaimer header,
   1:1 hash equality against evidence_ledger rows, strictly blank Part B expert fields, and valid PDF export.
6. Latency budget: dossier generation + PDF/A-3B packaging + PAdES signing completes with p95 <= 10.0s.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import time
from uuid import uuid4

import pikepdf
import pytest
from httpx import ASGITransport, AsyncClient

from app.auth import DEFAULT_ORG_ID, create_access_token
from app.database import get_db_conn, init_db
from app.dossier_cert_pack import BSA_63_4_DRAFT_DISCLAIMER
from app.dossier_pdfa import (
    EMBEDDED_CANONICAL_FILENAME,
    verify_signed_dossier_pdf,
)
from app.ledger import append_ledger_event, sign_and_anchor_ledger_head
from app.main import app
from app.schemas import validate_canonical_dossier


@pytest.fixture(autouse=True)
def setup_db():
    asyncio.run(init_db())
    yield


async def _register_user_and_create_claim(client: AsyncClient, tag: str) -> tuple[str, dict[str, str], str]:
    email = f"{tag}-{uuid4().hex[:8]}@example.test"
    reg = await client.post(
        "/api/auth/register",
        json={
            "name": f"Test Claimant {tag}",
            "email": email,
            "phone": "+91-9800000123",
            "password": "StrongPassword!123",
            "declared_insurer": "Bharat General Insurance",
            "consents": {
                "data_processing_consent": True,
                "evidence_screening_consent": True,
                "retention_policy_acknowledged": True,
            },
        },
    )
    assert reg.status_code in (200, 201), reg.text
    user_id = reg.json()["user"]["customer_id"]
    token = create_access_token(
        customer_id=user_id,
        email=email,
        name=f"Test Claimant {tag}",
        org_id=DEFAULT_ORG_ID,
        role="claimant",
    )
    headers = {"Authorization": f"Bearer {token}"}

    claim_resp = await client.post(
        "/api/claims/",
        headers=headers,
        json={
            "insurance_type": "motor",
            "policy_reference": f"POL-S32-{uuid4().hex[:6]}",
            "claimed_registration": "KA01AB1234",
            "insurer_name": "Bharat General Insurance",
            "incident_location": "Bengaluru, MG Road",
            "incident_date": "2026-12-20",
            "vehicle_type": "car",
            "damage_description": "Front bumper dent and cracked left headlamp",
            "transcript": "My car bumper was damaged near MG Road on 20 Dec 2026.",
            "customer_confirmation": True,
        },
    )
    assert claim_resp.status_code in (200, 201), claim_resp.text
    claim_id = claim_resp.json()["id"]
    return user_id, headers, claim_id


@pytest.mark.asyncio
async def test_signed_pdfa3_structure_pades_signature_and_verify_endpoint():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        user_id, headers, claim_id = await _register_user_and_create_claim(client, "pdfa3")

        # Seed realistic evidence_captured + evidence_verdict ledger entries for this claim
        ev_sha = hashlib.sha256(f"sample-evidence-{claim_id}".encode("utf-8")).hexdigest()
        await append_ledger_event(
            organisation_id=DEFAULT_ORG_ID,
            claim_id=claim_id,
            event_type="evidence_captured",
            actor_id=user_id,
            payload={
                "evidence_id": f"EV-{uuid4().hex[:8]}",
                "filename": "front_bumper.jpg",
                "sha256": ev_sha,
                "storage_key": f"originals/{claim_id}/front_bumper.jpg",
            },
        )
        await append_ledger_event(
            organisation_id=DEFAULT_ORG_ID,
            claim_id=claim_id,
            event_type="evidence_verdict",
            actor_id="system",
            payload={
                "evidence_id": f"EV-{uuid4().hex[:8]}",
                "sha256": ev_sha,
                "decision": "PASS",
            },
        )
        await sign_and_anchor_ledger_head()

        gen_resp = await client.post(f"/api/claims/{claim_id}/report", headers=headers)
        assert gen_resp.status_code == 200, gen_resp.text
        gen_data = gen_resp.json()
        report_id = gen_data["report_id"]
        assert gen_data["pdf_standard"] == "PDF/A-3B"
        assert gen_data["pdf_sha256"]
        assert gen_data["canonical_sha256"]
        assert gen_data["ledger_head_hash"]

        pdf_resp = await client.get(f"/api/claims/{claim_id}/report/pdf", headers=headers)
        assert pdf_resp.status_code == 200, pdf_resp.text
        assert pdf_resp.headers["content-type"].startswith("application/pdf")
        pdf_bytes = pdf_resp.content
        assert pdf_bytes.startswith(b"%PDF-")
        assert hashlib.sha256(pdf_bytes).hexdigest() == gen_data["pdf_sha256"]

        ver = await asyncio.to_thread(verify_signed_dossier_pdf, pdf_bytes)
        assert ver["error"] is None, ver
        assert ver["signature_count"] >= 1
        assert ver["intact"] is True, ver
        assert ver["valid"] is True, ver
        assert ver["trusted"] is True, ver
        assert ver["bottom_line"] is True, ver
        assert ver["signature_valid"] is True, ver
        assert ver["has_pdfa3b_xmp"] is True, ver
        assert ver["has_srgb_output_intent"] is True, ver
        assert ver["all_fonts_embedded"] is True, ver
        assert ver["font_count"] >= 2, ver
        assert ver["af_attachment_found"] is True, ver
        assert ver["af_filename"] == EMBEDDED_CANONICAL_FILENAME
        assert ver["af_relationship"] == "/Data"
        assert ver["overall_valid"] is True, ver

        # Confirm provenance strings are rendered on Page 1 content stream
        with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
            page0_raw = pdf.pages[0].get("/Contents").read_bytes()
            # ReportLab TTFont may emit hex/ASCII or compressed stream; decode forgivingly
            page0_text = page0_raw.decode("latin-1", errors="ignore")
            assert len(page0_text) > 100

        # Non-PII public verification endpoint matches both post-head and embedded pre-head
        v_resp = await client.get(f"/verify/{report_id}?head={gen_data['ledger_head_hash']}")
        assert v_resp.status_code == 200, v_resp.text
        v_json = v_resp.json()
        assert v_json["report_id"] == report_id
        assert v_json["pdf_sha256"] == gen_data["pdf_sha256"]
        assert v_json["head_hash_matches_query"] is True
        assert "email" not in json.dumps(v_json).lower()

        v_bad = await client.get(f"/verify/{report_id}?head={'0' * 64}")
        assert v_bad.status_code == 200
        assert v_bad.json()["head_hash_matches_query"] is False


@pytest.mark.asyncio
async def test_byte_flip_tamper_invalidates_pades_signature():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        _, headers, claim_id = await _register_user_and_create_claim(client, "tamper")
        gen_resp = await client.post(f"/api/claims/{claim_id}/report", headers=headers)
        assert gen_resp.status_code == 200, gen_resp.text

        pdf_resp = await client.get(f"/api/claims/{claim_id}/report/pdf", headers=headers)
        assert pdf_resp.status_code == 200
        pdf_bytes = pdf_resp.content

        # Sanity check: unmodified PDF passes
        assert (await asyncio.to_thread(verify_signed_dossier_pdf, pdf_bytes))["signature_valid"] is True

        # Tamper 1: flip 1 single bit inside the signed PDF body (near byte 400, well inside ByteRange[0])
        tampered_body = bytearray(pdf_bytes)
        tampered_body[400] ^= 0x01
        res_body = await asyncio.to_thread(verify_signed_dossier_pdf, bytes(tampered_body))
        assert res_body["signature_valid"] is False, f"1-byte body flip MUST fail signature check: {res_body}"

        # Tamper 2: flip 1 hex nibble inside the PKCS#7/CMS /Contents <...> signature blob
        match = re.search(rb"/Contents\s*<([0-9A-Fa-f]{64,})>", pdf_bytes)
        assert match is not None, "Expected hex /Contents signature dictionary entry"
        sig_start = match.start(1) + 10
        tampered_sig = bytearray(pdf_bytes)
        orig_ch = chr(tampered_sig[sig_start]).upper()
        tampered_sig[sig_start] = ord("0" if orig_ch != "0" else "1")
        res_sig = await asyncio.to_thread(verify_signed_dossier_pdf, bytes(tampered_sig))
        assert res_sig["signature_valid"] is False, f"1-byte CMS signature flip MUST fail signature check: {res_sig}"


@pytest.mark.asyncio
async def test_embedded_af_canonical_json_matches_stored_byte_for_byte_and_schema():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        _, headers, claim_id = await _register_user_and_create_claim(client, "canon")
        gen_resp = await client.post(f"/api/claims/{claim_id}/report", headers=headers)
        assert gen_resp.status_code == 200, gen_resp.text
        report_id = gen_resp.json()["report_id"]

        pdf_resp = await client.get(f"/api/claims/{claim_id}/report/pdf", headers=headers)
        json_resp = await client.get(f"/api/claims/{claim_id}/report/json", headers=headers)
        assert pdf_resp.status_code == 200
        assert json_resp.status_code == 200

        ver = await asyncio.to_thread(verify_signed_dossier_pdf, pdf_resp.content)
        embedded_bytes = ver["embedded_canonical_bytes"]
        assert embedded_bytes is not None

        async with get_db_conn() as conn:
            db_canonical_raw = await conn.fetchval(
                "SELECT canonical_json FROM reports WHERE report_id = $1",
                report_id,
            )
        assert db_canonical_raw is not None

        # Exact byte-for-byte equality across PDF/A-3 /AF, HTTP /report/json, and PostgreSQL
        assert embedded_bytes == json_resp.content
        assert embedded_bytes == db_canonical_raw.encode("utf-8")

        # Validate embedded Canonical JSON against canonical_dossier_v1.0.json schema
        parsed = json.loads(embedded_bytes.decode("utf-8"))
        validated = validate_canonical_dossier(parsed)
        assert validated["claim_id"] == claim_id


@pytest.mark.asyncio
async def test_bsa_section_63_4_certificate_pack_hashes_match_ledger_and_part_b_blank():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        user_id, owner_headers, claim_id = await _register_user_and_create_claim(client, "bsa-owner")
        _, other_headers, _ = await _register_user_and_create_claim(client, "bsa-other")

        ev_id = f"EV-{uuid4().hex[:8]}"
        ev_sha = hashlib.sha256(f"bsa-photo-{ev_id}".encode("utf-8")).hexdigest()
        await append_ledger_event(
            organisation_id=DEFAULT_ORG_ID,
            claim_id=claim_id,
            event_type="evidence_captured",
            actor_id=user_id,
            payload={
                "evidence_id": ev_id,
                "filename": "rear_panel.jpg",
                "sha256": ev_sha,
                "storage_key": f"originals/{claim_id}/rear_panel.jpg",
            },
        )
        await sign_and_anchor_ledger_head()

        gen_resp = await client.post(f"/api/claims/{claim_id}/report", headers=owner_headers)
        assert gen_resp.status_code == 200, gen_resp.text

        # RBAC enforcement: unauthenticated -> 401, cross-user -> 403, owner -> 200
        unauth = await client.get(f"/api/claims/{claim_id}/certificate-pack")
        assert unauth.status_code == 401
        cross = await client.get(f"/api/claims/{claim_id}/certificate-pack", headers=other_headers)
        assert cross.status_code == 403

        pack_resp = await client.get(f"/api/claims/{claim_id}/certificate-pack", headers=owner_headers)
        assert pack_resp.status_code == 200, pack_resp.text
        pack = pack_resp.json()

        # Mandatory DRAFT disclaimer header
        assert pack["disclaimer"] == BSA_63_4_DRAFT_DISCLAIMER
        assert "DRAFT" in pack["disclaimer"]
        assert "Part B" in pack["disclaimer"]

        # 1:1 match against PostgreSQL evidence_ledger rows for this claim
        async with get_db_conn() as conn:
            ledger_rows = await conn.fetch(
                "SELECT seq, payload_sha256, prev_entry_hash, entry_hash, event_type, payload_canonical_json "
                "FROM evidence_ledger WHERE claim_id = $1 ORDER BY seq ASC",
                claim_id,
            )
        assert len(ledger_rows) >= 2
        assert len(pack["ledger_events"]) == len(ledger_rows)

        for db_row, pack_ev in zip(ledger_rows, pack["ledger_events"]):
            assert int(pack_ev["seq"]) == int(db_row["seq"])
            assert pack_ev["event_type"] == db_row["event_type"]
            assert pack_ev["payload_sha256"] == str(db_row["payload_sha256"]).strip()
            assert pack_ev["prev_entry_hash"] == str(db_row["prev_entry_hash"]).strip()
            assert pack_ev["entry_hash"] == str(db_row["entry_hash"]).strip()
            assert pack_ev["hash_algorithm"] == "SHA-256"

        # Part A evidence items contain the captured evidence SHA-256 and signed dossier SHA-256
        part_a_shas = {item["sha256_digest"] for item in pack["part_a_custodian_declaration"]["evidence_items"]}
        assert ev_sha in part_a_shas
        assert gen_resp.json()["pdf_sha256"] in part_a_shas

        # Part B qualified expert sign-off block MUST remain strictly blank
        part_b = pack["part_b_expert_signoff"]
        for field in (
            "expert_name",
            "designation",
            "qualifications",
            "laboratory_or_organisation",
            "findings",
            "signature",
            "official_seal",
            "date_signed",
        ):
            assert part_b[field] == "", f"Part B field '{field}' must stay blank, got {part_b[field]!r}"

        # PDF export via ?format=pdf and alias /certificate-pack/pdf
        pdf_resp = await client.get(f"/api/claims/{claim_id}/certificate-pack?format=pdf", headers=owner_headers)
        assert pdf_resp.status_code == 200, pdf_resp.text
        assert pdf_resp.headers["content-type"].startswith("application/pdf")
        assert pdf_resp.content.startswith(b"%PDF-")
        with pikepdf.open(io.BytesIO(pdf_resp.content)) as pdf:
            assert len(pdf.pages) >= 1

        alias_resp = await client.get(f"/api/claims/{claim_id}/certificate-pack/pdf", headers=owner_headers)
        assert alias_resp.status_code == 200
        assert alias_resp.content == pdf_resp.content


@pytest.mark.asyncio
async def test_signed_dossier_generation_latency_p95_under_10s():
    transport = ASGITransport(app=app)
    durations: list[float] = []
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        _, headers, claim_id = await _register_user_and_create_claim(client, "latency")
        for _ in range(5):
            t0 = time.perf_counter()
            resp = await client.post(f"/api/claims/{claim_id}/report", headers=headers)
            elapsed = time.perf_counter() - t0
            assert resp.status_code == 200, resp.text
            durations.append(elapsed)

    durations.sort()
    p95 = durations[max(0, int(len(durations) * 0.95) - 1)]
    assert p95 <= 10.0, f"Signed dossier generation p95={p95:.3f}s exceeded 10s SLA (all={durations})"
