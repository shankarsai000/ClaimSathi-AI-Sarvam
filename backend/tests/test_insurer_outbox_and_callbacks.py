"""
ClaimSathi AI — Transactional Outbox, MockInsurerAdapter & Signed Insurer Callback Tests [S2.6][G-09].
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.auth import create_access_token
from app.claims.state_machine import transition_claim_status
from app.database import get_claim, get_db_tx, init_db, insert_claim
from app.dossier_engine import generate_claim_dossier_and_report
from app.integrations import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    get_adapter,
    register_adapter,
    sign_webhook_payload,
)
from app.integrations.adapter import AdapterAck, InsurerAdapter
from app.integrations.outbox import OutboxDispatcher, enqueue_claim_submission_outbox, get_outbox_event_by_id
from app.main import app
from app.models import ClaimRecord, ClaimStatus

transport = ASGITransport(app=app)


def _auth_headers(user_id: str = "USR-100001", role: str = "claimant", org_id: str = "ORG-DEFAULT") -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name=f"User {user_id}",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def setup_env(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    asyncio.run(init_db())


async def _seed_dossier_ready_claim(claim_id: str) -> tuple[str, dict]:
    now = datetime.now(timezone.utc)
    rec = ClaimRecord(
        id=claim_id,
        customer_id="USR-100001",
        organisation_id="ORG-DEFAULT",
        policy_reference="MOT-2026-OB-1001",
        incident_location="Bengaluru",
        incident_date="2026-12-03",
        vehicle_type="car",
        damage_description="Left fender dent",
        transcript="Left fender dented near Indiranagar",
        status=ClaimStatus.INTAKE_CONFIRMED,
        created_at=now,
        updated_at=now,
    )
    await insert_claim(rec)
    rpt = await generate_claim_dossier_and_report(claim_id, requesting_user_id="USR-100001")
    return claim_id, rpt["canonical_schema"]


@pytest.mark.asyncio
async def test_outbox_enqueue_dispatch_idempotency_and_dead_letter():
    """Verify atomic 202 enqueue, idempotency, OutboxDispatcher delivery, retries & dead-letter fallback."""
    claim_id = f"CS-OBX-{uuid4().hex[:6].upper()}"
    await _seed_dossier_ready_claim(claim_id)
    hdrs = _auth_headers("USR-100001", "claimant", "ORG-DEFAULT")

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        idem = f"submit-{claim_id}-a"
        resp1 = await client.post(
            f"/api/v1/claims/{claim_id}/submit-insurer",
            headers=hdrs,
            json={"recipient": "DEMO_INSURER_B", "idempotency_key": idem},
        )
        assert resp1.status_code == 202, resp1.text
        body1 = resp1.json()
        assert body1["status"] == ClaimStatus.QUEUED_FOR_SUBMISSION.value
        assert body1["created_now"] is True

        # Idempotent retry returns the same outbox_id without duplicate row
        resp2 = await client.post(
            f"/api/v1/claims/{claim_id}/submit-insurer",
            headers=hdrs,
            json={"recipient": "DEMO_INSURER_B", "idempotency_key": idem},
        )
        assert resp2.status_code == 202
        assert resp2.json()["outbox_id"] == body1["outbox_id"]
        assert resp2.json()["created_now"] is False

    claim_mid = await get_claim(claim_id)
    assert claim_mid is not None
    assert claim_mid.status == ClaimStatus.QUEUED_FOR_SUBMISSION

    dispatched = await OutboxDispatcher(worker_id="test-dispatcher").dispatch_event_by_id(body1["outbox_id"])
    assert dispatched is not None
    assert dispatched["status"] == "dispatched"
    assert dispatched["submission_id"].startswith("DEMO-SUB-")
    assert dispatched["external_reference"].startswith("SRK-FNOL-")

    claim_after = await get_claim(claim_id)
    assert claim_after is not None
    assert claim_after.status == ClaimStatus.SUBMITTED_TO_INSURER

    # Test retryable -> dead_letter -> requires_action transition on failing adapter
    class _FailingAdapter(InsurerAdapter):
        adapter_id = "TEST_FAILING_ADAPTER"
        display_name = "Failing Test Adapter"
        channel = "API"

        def map_canonical(self, canonical: dict) -> dict:
            return canonical

        async def submit_dossier(self, canonical: dict, idempotency_key: str) -> AdapterAck:
            raise ConnectionError("Simulated insurer endpoint 503 outage")

        def get_webhook_secret(self) -> str:
            return "unused"

    register_adapter(_FailingAdapter())
    claim_dlq_id = f"CS-DLQ-{uuid4().hex[:6].upper()}"
    _, canonical2 = await _seed_dossier_ready_claim(claim_dlq_id)
    outbox_dlq, created = await enqueue_claim_submission_outbox(
        claim_id=claim_dlq_id,
        organisation_id="ORG-DEFAULT",
        recipient_adapter="TEST_FAILING_ADAPTER",
        canonical_payload=canonical2,
        idempotency_key=f"dlq-{claim_dlq_id}",
        actor_id="USR-100001",
        actor_role="claimant",
        max_attempts=2,
    )
    assert created is True
    dispatcher = OutboxDispatcher(worker_id="dlq-dispatcher", base_backoff_seconds=0.01)

    res1 = await dispatcher.dispatch_event_by_id(outbox_dlq["outbox_id"])
    assert res1 is not None and res1["status"] == "failed_retryable"
    assert res1["attempts"] == 1

    await asyncio.sleep(0.05)
    res2 = await dispatcher.dispatch_event_by_id(outbox_dlq["outbox_id"])
    assert res2 is not None and res2["status"] == "dead_letter"
    assert res2["attempts"] == 2

    dlq_final = await get_outbox_event_by_id(outbox_dlq["outbox_id"])
    assert dlq_final is not None and dlq_final["status"] == "dead_letter"
    dlq_claim = await get_claim(claim_dlq_id)
    assert dlq_claim is not None and dlq_claim.status == ClaimStatus.REQUIRES_ACTION


@pytest.mark.asyncio
async def test_signed_webhook_callbacks_replay_out_of_order_and_human_decline():
    """Verify HMAC + replay window, duplicate/delayed/out-of-order callbacks & human-only decline."""
    claim_id = f"CS-CBK-{uuid4().hex[:6].upper()}"
    _, canonical = await _seed_dossier_ready_claim(claim_id)
    outbox_ev, _ = await enqueue_claim_submission_outbox(
        claim_id=claim_id,
        organisation_id="ORG-DEFAULT",
        recipient_adapter="DEMO_INSURER_A",
        canonical_payload=canonical,
        idempotency_key=f"cbk-{claim_id}",
        actor_id="USR-100001",
        actor_role="claimant",
    )
    dispatched = await OutboxDispatcher(worker_id="cbk-dispatcher").dispatch_event_by_id(outbox_ev["outbox_id"])
    assert dispatched is not None
    submission_id = dispatched["submission_id"]
    secret = get_adapter("DEMO_INSURER_A").get_webhook_secret()

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Invalid signature -> 401
        raw_bad = json.dumps(
            {
                "external_event_id": f"evt-bad-{uuid4().hex[:6]}",
                "claim_id": claim_id,
                "submission_id": submission_id,
                "event_status": "acknowledged",
            }
        ).encode("utf-8")
        r_bad_sig = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=raw_bad,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: "sha256=" + "0" * 64,
                TIMESTAMP_HEADER: str(int(time.time())),
            },
        )
        assert r_bad_sig.status_code == 401

        # 2. Expired replay window (>300s old) -> 401 even with valid HMAC
        old_ts = int(time.time()) - 600
        old_sig, old_ts_str = sign_webhook_payload(secret, raw_bad, timestamp=old_ts)
        r_replay = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=raw_bad,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: old_sig,
                TIMESTAMP_HEADER: old_ts_str,
            },
        )
        assert r_replay.status_code == 401

        # 3. Valid progression: jump directly to under_surveyor_review (t=now)
        t_review = int(time.time())
        evt_review_id = f"evt-rev-{uuid4().hex[:8]}"
        body_review = json.dumps(
            {
                "external_event_id": evt_review_id,
                "claim_id": claim_id,
                "submission_id": submission_id,
                "event_status": "under_surveyor_review",
                "reason": "Surveyor Rajesh assigned",
            }
        ).encode("utf-8")
        sig_rev, ts_rev = sign_webhook_payload(secret, body_review, timestamp=t_review)
        r_rev = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=body_review,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sig_rev,
                TIMESTAMP_HEADER: ts_rev,
            },
        )
        assert r_rev.status_code == 200, r_rev.text
        assert r_rev.json()["applied"] is True
        assert r_rev.json()["claim_status"] == ClaimStatus.UNDER_SURVEYOR_REVIEW.value

        # 4. Duplicate external_event_id -> ignored idempotently
        r_dup = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=body_review,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sig_rev,
                TIMESTAMP_HEADER: ts_rev,
            },
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["status"] == "duplicate_ignored"
        assert r_dup.json()["applied"] is False

        # 5. Delayed / out-of-order `acknowledged` callback must NOT regress from `under_surveyor_review`
        body_ack_late = json.dumps(
            {
                "external_event_id": f"evt-ack-late-{uuid4().hex[:8]}",
                "claim_id": claim_id,
                "submission_id": submission_id,
                "event_status": "acknowledged",
                "reason": "Delayed acknowledgment packet",
            }
        ).encode("utf-8")
        sig_ack, ts_ack = sign_webhook_payload(secret, body_ack_late, timestamp=t_review - 10)
        r_late = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=body_ack_late,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sig_ack,
                TIMESTAMP_HEADER: ts_ack,
            },
        )
        assert r_late.status_code == 200
        assert r_late.json()["applied"] is False
        assert r_late.json()["claim_status"] == ClaimStatus.UNDER_SURVEYOR_REVIEW.value

        # 6. Automated `declined_recommended` webhook escalates to `requires_action`, NEVER `closed_declined_human`
        body_decl_rec = json.dumps(
            {
                "external_event_id": f"evt-decl-rec-{uuid4().hex[:8]}",
                "claim_id": claim_id,
                "submission_id": submission_id,
                "event_status": "declined_recommended",
                "reason": "Discrepancy flagged by insurer rules",
            }
        ).encode("utf-8")
        sig_dec, ts_dec = sign_webhook_payload(secret, body_decl_rec, timestamp=int(time.time()) + 1)
        r_decl_rec = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=body_decl_rec,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sig_dec,
                TIMESTAMP_HEADER: ts_dec,
            },
        )
        assert r_decl_rec.status_code == 200
        assert r_decl_rec.json()["applied"] is True
        assert r_decl_rec.json()["claim_status"] == ClaimStatus.REQUIRES_ACTION.value

        # 7. Claimant or empty reason CANNOT set `closed_declined_human`; only adjuster/org_admin with reason can!
        claimant_hdrs = _auth_headers("USR-100001", "claimant", "ORG-DEFAULT")
        r_clm_decline = await client.post(
            f"/api/v1/claims/{claim_id}/transition",
            headers=claimant_hdrs,
            json={"target_state": "closed_declined_human", "reason": "Unauthorized attempt"},
        )
        assert r_clm_decline.status_code == 403

        adjuster_hdrs = _auth_headers("ADJ-1", "adjuster", "ORG-DEFAULT")
        r_adj_no_reason = await client.post(
            f"/api/v1/claims/{claim_id}/transition",
            headers=adjuster_hdrs,
            json={"target_state": "closed_declined_human", "reason": "   "},
        )
        assert r_adj_no_reason.status_code == 400

        r_adj_decline = await client.post(
            f"/api/v1/claims/{claim_id}/transition",
            headers=adjuster_hdrs,
            json={"target_state": "closed_declined_human", "reason": "Confirmed exclusion after human review"},
        )
        assert r_adj_decline.status_code == 200
        assert r_adj_decline.json()["to_status"] == ClaimStatus.CLOSED_DECLINED_HUMAN.value

        # 8. Post-terminal webhook callback cannot mutate closed claim
        body_post_term = json.dumps(
            {
                "external_event_id": f"evt-term-{uuid4().hex[:8]}",
                "claim_id": claim_id,
                "submission_id": submission_id,
                "event_status": "approved_for_settlement",
            }
        ).encode("utf-8")
        sig_pt, ts_pt = sign_webhook_payload(secret, body_post_term, timestamp=int(time.time()) + 2)
        r_post_term = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=body_post_term,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sig_pt,
                TIMESTAMP_HEADER: ts_pt,
            },
        )
        assert r_post_term.status_code == 200
        assert r_post_term.json()["applied"] is False
        assert r_post_term.json()["claim_status"] == ClaimStatus.CLOSED_DECLINED_HUMAN.value

    # Also test direct approved_for_settlement path on a second claim
    claim_ok_id = f"CS-OK-{uuid4().hex[:6].upper()}"
    _, canon_ok = await _seed_dossier_ready_claim(claim_ok_id)
    async with get_db_tx() as conn:
        await transition_claim_status(
            conn,
            claim_ok_id,
            ClaimStatus.QUEUED_FOR_SUBMISSION,
            actor_id="USR-100001",
            actor_role="claimant",
        )
        await transition_claim_status(
            conn,
            claim_ok_id,
            ClaimStatus.SUBMITTED_TO_INSURER,
            actor_id="SYSTEM",
            actor_role="system",
        )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body_ok = json.dumps(
            {
                "external_event_id": f"evt-ok-{uuid4().hex[:8]}",
                "claim_id": claim_ok_id,
                "event_status": "approved_for_settlement",
                "reason": "Settlement cleared by carrier",
            }
        ).encode("utf-8")
        sig_ok, ts_ok = sign_webhook_payload(secret, body_ok, timestamp=int(time.time()))
        r_ok = await client.post(
            "/api/v1/insurer-callbacks/DEMO_INSURER_A",
            content=body_ok,
            headers={
                "Content-Type": "application/json",
                SIGNATURE_HEADER: sig_ok,
                TIMESTAMP_HEADER: ts_ok,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["applied"] is True
        assert r_ok.json()["claim_status"] == ClaimStatus.APPROVED_FOR_SETTLEMENT.value
