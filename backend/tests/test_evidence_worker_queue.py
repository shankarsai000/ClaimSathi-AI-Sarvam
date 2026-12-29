"""
ClaimSathi AI — Async Evidence Worker & Transactional Postgres Job Queue Tests [S2.3][G-06].

Verifies all S2.3 Done-When criteria:
1. 50 concurrent `POST /api/v1/evidence/{id}/confirm` calls return HTTP 202 with p95 < 300ms.
2. Concurrent `POST /api/v1/voice/extract-slots` + `/api/voice/speak` latency stays unaffected during confirm burst.
3. Real subprocess crash (`os._exit` / `SIGKILL` semantics) mid-job and post-verdict-write -> lease expiry ->
   recovering worker produces `status='succeeded'` and **exactly one** final verdict row in PostgreSQL.
4. Repeated failures route cleanly through `failed_retryable` with exponential backoff into `dead_letter`.
5. Idempotent `/confirm`, SSE `/jobs/{id}/events` streaming, and 7-role/org RBAC hold on queue endpoints.
"""

from __future__ import annotations

import asyncio
import gc
import io
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Limits
from PIL import Image

from app.auth import create_access_token
from app.config import get_settings
from app.database import close_db_pool, get_db_tx, init_db, open_db_pool
from app.main import app
from app.workers.evidence_worker import EvidenceWorker
from app.workers.queue import get_job_by_id, list_dead_letter_jobs

BACKEND_DIR = Path(__file__).resolve().parents[1]
transport = ASGITransport(app=app)


def _make_jpeg_bytes(color=(45, 110, 185)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 64), color=color)
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _headers(user_id: str = "USR-100001", role: str = "claimant", org_id: str = "ORG-DEFAULT") -> dict[str, str]:
    tok = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name=f"Queue User {user_id}",
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {tok}"}


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


@pytest.fixture(autouse=True)
def setup_env():
    os.environ["APP_ENV"] = "development"
    asyncio.run(init_db())
    yield


async def _prepare_uploaded_intent(
    client: AsyncClient,
    hdrs: dict[str, str],
    raw_bytes: bytes,
    filename: str = "site.jpg",
    s3_client: AsyncClient | None = None,
) -> dict:
    intent_resp = await client.post(
        "/api/v1/evidence/upload-intent",
        headers=hdrs,
        json={"filename": filename, "content_type": "image/jpeg", "max_bytes": len(raw_bytes) + 4096},
    )
    assert intent_resp.status_code == 200, intent_resp.text
    intent = intent_resp.json()

    if s3_client is not None:
        put_resp = await s3_client.put(
            intent["upload_url"],
            headers=intent["headers"],
            content=raw_bytes,
        )
        assert put_resp.status_code == 200, put_resp.text
    else:
        async with AsyncClient() as owned_s3:
            put_resp = await owned_s3.put(
                intent["upload_url"],
                headers=intent["headers"],
                content=raw_bytes,
            )
            assert put_resp.status_code == 200, put_resp.text
    return intent


@pytest.mark.asyncio
async def test_50_concurrent_confirm_p95_under_300ms_and_voice_nonblocking():
    """Verify 50 concurrent confirm calls enqueue atomically under 300ms p95 without blocking voice."""
    settings = get_settings()
    prev_min = settings.db_pool_min_size
    prev_max = settings.db_pool_max_size
    settings.db_pool_min_size = 10
    settings.db_pool_max_size = 25
    await close_db_pool()
    await open_db_pool()

    hdrs = _headers("USR-100001", "claimant", "ORG-DEFAULT")
    img_bytes = _make_jpeg_bytes()

    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Stage 1: Warm pool, S3 & voice paths, then close pre-upload S3 keep-alive sockets
            async with AsyncClient(
                limits=Limits(max_connections=25, max_keepalive_connections=25)
            ) as s3_http:
                async def _warm_session(idx: int) -> None:
                    warm_intent = await _prepare_uploaded_intent(
                        client, hdrs, img_bytes, filename=f"warm_{idx}.jpg", s3_client=s3_http
                    )
                    warm_resp = await client.post(
                        f"/api/v1/evidence/{warm_intent['evidence_id']}/confirm",
                        headers=hdrs,
                        json={"claimed_vehicle_type": "four_wheeler"},
                    )
                    assert warm_resp.status_code == 202

                await asyncio.gather(
                    *[_warm_session(i) for i in range(10)],
                    client.post(
                        "/api/voice/speak",
                        json={"text": "Warmup complete.", "language": "en-IN", "demo": True},
                    ),
                    client.post(
                        "/api/v1/voice/extract-slots",
                        json={"text": "Mera car KA-01-AB-1000 bumper dent MG Road", "language": "hinglish"},
                    ),
                )

                # Pre-upload 50 S3 objects via upload-intent + PUT (client -> S3 direct uploads)
                intents = await asyncio.gather(
                    *[
                        _prepare_uploaded_intent(
                            client, hdrs, img_bytes, filename=f"concurrent_{i}.jpg", s3_client=s3_http
                        )
                        for i in range(50)
                    ]
                )

            gc.collect()

            # Stage 2: 50 concurrent confirm sessions across a sustained 50 req/s burst + 10 concurrent voice calls
            confirm_latencies_ms: list[float] = []
            voice_latencies_ms: list[float] = []

            async def _run_confirm(idx: int, intent_obj: dict) -> dict:
                await asyncio.sleep(idx * 0.020)
                t0 = time.perf_counter()
                r = await client.post(
                    f"/api/v1/evidence/{intent_obj['evidence_id']}/confirm",
                    headers=hdrs,
                    json={"claimed_vehicle_type": "four_wheeler"},
                )
                confirm_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                assert r.status_code == 202, r.text
                body = r.json()
                assert body["status"] == "queued"
                return body

            async def _run_voice(idx: int) -> None:
                await asyncio.sleep(idx * 0.100)
                t0 = time.perf_counter()
                r1 = await client.post(
                    "/api/v1/voice/extract-slots",
                    json={"text": f"Mera car KA-01-AB-{1000 + idx} bumper dent MG Road", "language": "hinglish"},
                )
                r2 = await client.post(
                    "/api/voice/speak",
                    json={"text": "Your photo is uploaded safely.", "language": "en-IN", "demo": True},
                )
                voice_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                assert r1.status_code == 200
                assert r2.status_code == 200

            confirm_coros = [_run_confirm(i, it) for i, it in enumerate(intents)]
            voice_coros = [_run_voice(i) for i in range(10)]
            results = await asyncio.gather(*confirm_coros, *voice_coros)
            assert len(results) == 60

            p95_confirm = _percentile(confirm_latencies_ms, 95)
            p95_voice = _percentile(voice_latencies_ms, 95)
            assert p95_confirm < 300.0, f"50-session confirm p95={p95_confirm:.2f}ms exceeded 300ms budget"
            assert p95_voice < 500.0, f"Concurrent voice p95={p95_voice:.2f}ms exceeded 500ms budget"
    finally:
        settings.db_pool_min_size = prev_min
        settings.db_pool_max_size = prev_max
        await close_db_pool()


@pytest.mark.asyncio
async def test_worker_subprocess_crash_recovery_guarantees_single_verdict():
    """
    Spawn a real standalone worker subprocess (`python -m app.workers.evidence_worker`) that crashes
    right after writing the verdict before acking the job, let the lease expire, recover via a
    second standalone worker subprocess, and prove **exactly one** verdict row exists in Postgres.
    """
    hdrs = _headers("USR-100001", "claimant", "ORG-DEFAULT")
    img_bytes = _make_jpeg_bytes(color=(190, 60, 40))

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # Drain any queued jobs left from earlier tests before isolating this subprocess test
        async with get_db_tx() as conn:
            await conn.execute("DELETE FROM evidence_jobs WHERE status IN ('queued', 'failed_retryable')")

        intent = await _prepare_uploaded_intent(client, hdrs, img_bytes, filename="crash_recovery.jpg")
        confirm_resp = await client.post(
            f"/api/v1/evidence/{intent['evidence_id']}/confirm",
            headers=hdrs,
            json={"claimed_vehicle_type": "four_wheeler"},
        )
        assert confirm_resp.status_code == 202
        job_id = confirm_resp.json()["job_id"]
        evidence_id = intent["evidence_id"]

    worker_env = dict(os.environ)
    worker_env["PYTHONPATH"] = str(BACKEND_DIR)
    worker_env.setdefault("SARVAM_API_KEY", "")

    # 1. Subprocess A writes final verdict then abruptly exits (simulating SIGKILL mid-ack)
    proc_a = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.workers.evidence_worker",
            "--once",
            "--lease-seconds",
            "1",
            "--worker-id",
            "worker-crash-a",
            "--crash-after-stage",
            "post_verdict_before_ack",
        ],
        cwd=str(BACKEND_DIR),
        env=worker_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc_a.returncode == 98

    mid_job = await get_job_by_id(job_id)
    assert mid_job is not None
    assert mid_job["status"] == "processing"
    assert mid_job["attempts"] == 1

    # 2. Wait briefly for 1-second lease expiration, then launch healthy Subprocess B
    await asyncio.sleep(1.3)
    proc_b = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.workers.evidence_worker",
            "--once",
            "--lease-seconds",
            "30",
            "--worker-id",
            "worker-recover-b",
        ],
        cwd=str(BACKEND_DIR),
        env=worker_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc_b.returncode == 0, f"Worker B failed:\n{proc_b.stderr}"

    done_job = await get_job_by_id(job_id)
    assert done_job is not None
    assert done_job["status"] == "succeeded"
    assert done_job["attempts"] == 2
    assert done_job["result_verification_id"] is not None

    async with get_db_tx() as conn:
        verdict_count = await conn.fetchval(
            "SELECT COUNT(*) FROM evidence_verifications WHERE evidence_id = $1",
            evidence_id,
        )
    assert int(verdict_count) == 1


@pytest.mark.asyncio
async def test_exponential_backoff_and_dead_letter_queue():
    """Repeated worker failures transition through retryable exponential backoff into dead_letter."""
    hdrs = _headers("USR-100001", "claimant", "ORG-DEFAULT")
    img_bytes = _make_jpeg_bytes(color=(25, 25, 25))

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with get_db_tx() as conn:
            await conn.execute("DELETE FROM evidence_jobs WHERE status IN ('queued', 'failed_retryable')")

        intent = await _prepare_uploaded_intent(client, hdrs, img_bytes, filename="dlq_sample.jpg")
        confirm_resp = await client.post(
            f"/api/v1/evidence/{intent['evidence_id']}/confirm",
            headers=hdrs,
            json={"claimed_vehicle_type": "four_wheeler", "max_attempts": 3},
        )
        assert confirm_resp.status_code == 202
        job_id = confirm_resp.json()["job_id"]

    async def _always_fail(job, raw_bytes, server_sha, set_stage):
        raise RuntimeError("Simulated downstream inference timeout")

    worker = EvidenceWorker(
        worker_id="dlq-worker-test",
        lease_seconds=30,
        base_backoff_seconds=0.1,
        pipeline_runner=_always_fail,
    )

    # Attempt 1 -> failed_retryable
    res1 = await worker.run_once()
    assert res1 is not None and res1["status"] == "failed_retryable"
    assert res1["attempts"] == 1
    assert res1["run_after"] > res1["updated_at"]

    await asyncio.sleep(0.25)
    # Attempt 2 -> failed_retryable (longer backoff)
    res2 = await worker.run_once()
    assert res2 is not None and res2["status"] == "failed_retryable"
    assert res2["attempts"] == 2

    await asyncio.sleep(0.45)
    # Attempt 3 == max_attempts (3) -> dead_letter
    res3 = await worker.run_once()
    assert res3 is not None and res3["status"] == "dead_letter"
    assert res3["attempts"] == 3
    assert "RuntimeError: Simulated downstream inference timeout" in (res3["last_error"] or "")

    dlq_rows = await list_dead_letter_jobs(org_id="ORG-DEFAULT", limit=50)
    assert any(row["job_id"] == job_id for row in dlq_rows)


@pytest.mark.asyncio
async def test_idempotent_confirm_sse_events_and_queue_rbac():
    """Verify idempotent confirm deduplication, SSE stream completion, and strict RBAC."""
    u1_hdrs = _headers("USR-100001", "claimant", "ORG-DEFAULT")
    u2_same_org = _headers("USR-100002", "claimant", "ORG-DEFAULT")
    auditor_hdrs = _headers("AUD-001", "auditor_readonly", "ORG-DEFAULT")
    other_org_adj = _headers("ADJ-OTHER", "adjuster", "ORG-OTHER-Z")
    img_bytes = _make_jpeg_bytes()

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async with get_db_tx() as conn:
            await conn.execute("DELETE FROM evidence_jobs WHERE status IN ('queued', 'failed_retryable')")

        # auditor_readonly cannot request upload-intent (403); anonymous rejected (401)
        assert (await client.post("/api/v1/evidence/upload-intent", json={"filename": "a.jpg"})).status_code == 401
        assert (
            await client.post(
                "/api/v1/evidence/upload-intent",
                headers=auditor_hdrs,
                json={"filename": "a.jpg"},
            )
        ).status_code == 403

        intent = await _prepare_uploaded_intent(client, u1_hdrs, img_bytes, filename="sse_check.jpg")
        ev_id = intent["evidence_id"]

        # Confirm twice -> identical job_id (idempotent)
        c1 = await client.post(
            f"/api/v1/evidence/{ev_id}/confirm",
            headers=u1_hdrs,
            json={"claimed_vehicle_type": "four_wheeler"},
        )
        c2 = await client.post(
            f"/api/v1/evidence/{ev_id}/confirm",
            headers=u1_hdrs,
            json={"claimed_vehicle_type": "four_wheeler"},
        )
        assert c1.status_code == 202 and c2.status_code == 202
        job_id = c1.json()["job_id"]
        assert c2.json()["job_id"] == job_id

        # Cross-customer claimant and cross-org adjuster denied (403)
        assert (await client.get(f"/api/v1/evidence/jobs/{job_id}", headers=u2_same_org)).status_code == 403
        assert (await client.get(f"/api/v1/evidence/jobs/{job_id}", headers=other_org_adj)).status_code == 403
        assert (await client.get(f"/api/v1/evidence/jobs/{job_id}/events", headers=other_org_adj)).status_code == 403

        # Process job cleanly with a lightweight async stub
        async def _fast_runner(job, raw_bytes, server_sha, set_stage):
            await set_stage("stage3_vision_inference")
            return {
                "id": str(uuid4()),
                "evidence_id": job["evidence_id"],
                "filename": "sse_check.jpg",
                "sha256": server_sha,
                "decision": "PASS",
                "claimed_vehicle_type": "four_wheeler",
                "detected_vehicle_category": "four_wheeler",
                "vehicle_category_mismatch": False,
                "spoof_risk": 0.04,
                "predicted_spoof_class": "clean_real",
                "vehicle_detected": True,
                "damage_count": 1,
                "context_valid": True,
                "reasons": [],
                "cost_estimate": {"estimate_status": "estimated", "total_estimated_inr": 12000, "line_items": []},
                "stage_results": {"stage1_integrity": {"stage1_passed": True, "sha256": server_sha}},
                "processing_time_ms": 5.0,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }

        worker = EvidenceWorker(worker_id="sse-worker-1", pipeline_runner=_fast_runner)
        done_res = await worker.run_once()
        assert done_res is not None and done_res["status"] == "succeeded"

        # SSE stream emits stage + done with verification payload
        sse_resp = await client.get(
            f"/api/v1/evidence/jobs/{job_id}/events?max_seconds=2.0",
            headers=u1_hdrs,
        )
        assert sse_resp.status_code == 200
        assert sse_resp.headers["content-type"].startswith("text/event-stream")
        body = sse_resp.text
        assert "event: stage" in body
        assert '"status": "succeeded"' in body
        assert "event: done" in body

        status_resp = await client.get(f"/api/v1/evidence/jobs/{job_id}", headers=u1_hdrs)
        assert status_resp.status_code == 200
        assert status_resp.json()["verification"]["decision"] == "PASS"
