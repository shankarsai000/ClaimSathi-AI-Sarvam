"""Executable 50-Session End-to-End Async Load Test Runner [S2.10][G-17].

Runs `N` (default 50) concurrent claim sessions against live PostgreSQL + S3/MinIO +
`EvidenceWorker`, measuring exact per-endpoint and aggregate non-model API `p50`/`p95`/`p99`
latency and error rate.

SLA Budgets:
- Aggregate non-model API `p95 <= 300.0 ms`
- Total request error rate `< 0.005` (0.5%)

Usage:
    python tests/load/run_load_test.py --sessions 50 --base-url http://127.0.0.1:8080 --token <jwt>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import ssl
import sys
import time
from collections import defaultdict
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from uuid import uuid4

import httpx
from PIL import Image

# Cached once at module import to avoid ~794ms Windows cert-store load stalls per AsyncClient
_SHARED_SSL_CONTEXT = ssl.create_default_context()


def make_test_jpeg(color: tuple[int, int, int] = (90, 120, 160)) -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", (64, 64), color=color)
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


async def run_claim_load_sessions(
    *,
    sessions: int = 50,
    base_url: str = "http://test",
    api_transport: Optional[httpx.AsyncBaseTransport] = None,
    token_factory: Callable[[int], str],
    process_worker_fn: Optional[Callable[[], Any]] = None,
    p95_budget_ms: float = 300.0,
    dossier_p95_budget_ms: float = 10000.0,
    error_rate_budget: float = 0.005,
    arrival_stagger_seconds: float = 0.20,
    step_think_seconds: float = 1.0,
) -> Dict[str, Any]:
    """Execute `sessions` concurrent claim flows and return structured SLA metrics."""
    non_model_latencies: List[float] = []
    dossier_latencies: List[float] = []
    endpoint_latencies: Dict[str, List[float]] = defaultdict(list)
    total_requests = 0
    failed_requests = 0
    completed_sessions = 0
    lock = asyncio.Lock()

    async def _record(
        endpoint: str,
        elapsed_ms: float,
        ok: bool,
        is_non_model: bool,
        is_dossier: bool = False,
    ) -> None:
        nonlocal total_requests, failed_requests
        async with lock:
            total_requests += 1
            if not ok:
                failed_requests += 1
            endpoint_latencies[endpoint].append(elapsed_ms)
            if is_non_model:
                non_model_latencies.append(elapsed_ms)
            if is_dossier:
                dossier_latencies.append(elapsed_ms)

    sample_jpegs = [make_test_jpeg(((i * 37) % 255, (i * 53) % 255, (i * 71) % 255)) for i in range(max(1, sessions))]

    async def _run_one(idx: int, api_client: httpx.AsyncClient, s3_client: httpx.AsyncClient) -> None:
        nonlocal completed_sessions
        if arrival_stagger_seconds > 0 and idx > 0:
            await asyncio.sleep(idx * arrival_stagger_seconds)
        hdrs = {"Authorization": f"Bearer {token_factory(idx)}"}
        tag = f"LOAD-{idx:03d}-{uuid4().hex[:6]}"
        jpeg_bytes = sample_jpegs[idx]

        # 1. Auth check (non-model)
        t0 = time.perf_counter()
        r_me = await api_client.get("/api/auth/me", headers=hdrs)
        await _record("GET /api/auth/me", (time.perf_counter() - t0) * 1000.0, r_me.status_code == 200, True)
        if r_me.status_code != 200:
            return
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 2. Voice turn (NLU/model step — tracked separately from non-model API p95)
        t0 = time.perf_counter()
        r_voice = await api_client.post(
            "/api/voice/converse",
            headers=hdrs,
            json={
                "message": "My car had a front bumper dent near Indiranagar yesterday.",
                "language": "en-IN",
                "known_fields": {},
            },
        )
        await _record("POST /api/voice/converse", (time.perf_counter() - t0) * 1000.0, r_voice.status_code == 200, False)
        if r_voice.status_code != 200:
            return
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 3. Claim creation (non-model)
        t0 = time.perf_counter()
        r_claim = await api_client.post(
            "/api/claims/",
            headers=hdrs,
            json={
                "policy_reference": f"POL-{tag}",
                "incident_location": "Bengaluru",
                "incident_date": "2026-12-20",
                "vehicle_type": "car",
                "damage_description": f"Front bumper dent ({tag})",
                "transcript": "My car had a front bumper dent near Indiranagar.",
            },
        )
        await _record("POST /api/claims/", (time.perf_counter() - t0) * 1000.0, r_claim.status_code == 201, True)
        if r_claim.status_code != 201:
            return
        claim_id = r_claim.json()["id"]
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 4a. Presigned upload intent (non-model)
        t0 = time.perf_counter()
        r_intent = await api_client.post(
            "/api/v1/evidence/upload-intent",
            headers=hdrs,
            json={
                "claim_id": claim_id,
                "filename": f"{tag}.jpg",
                "content_type": "image/jpeg",
                "max_bytes": 5 * 1024 * 1024,
            },
        )
        await _record(
            "POST /api/v1/evidence/upload-intent",
            (time.perf_counter() - t0) * 1000.0,
            r_intent.status_code == 200,
            True,
        )
        if r_intent.status_code != 200:
            return
        intent = r_intent.json()
        evidence_id = intent["evidence_id"]
        upload_url = intent.get("upload_url") or intent.get("url")
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 4b. Direct S3 PUT (object storage transfer — tracked separately from API p95)
        t0 = time.perf_counter()
        r_put = await s3_client.put(upload_url, content=jpeg_bytes, headers={"Content-Type": "image/jpeg"})
        await _record("PUT s3-presigned", (time.perf_counter() - t0) * 1000.0, r_put.status_code in (200, 204), False)
        if r_put.status_code not in (200, 204):
            return
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 4c. Confirm upload & enqueue evidence_jobs atomically (non-model)
        t0 = time.perf_counter()
        r_confirm = await api_client.post(
            f"/api/v1/evidence/{evidence_id}/confirm",
            headers=hdrs,
            json={"claimed_vehicle_type": "four_wheeler"},
        )
        await _record(
            "POST /api/v1/evidence/{id}/confirm",
            (time.perf_counter() - t0) * 1000.0,
            r_confirm.status_code == 202,
            True,
        )
        if r_confirm.status_code != 202:
            return
        job_id = r_confirm.json()["job_id"]
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 5. Status poll (non-model)
        t0 = time.perf_counter()
        r_poll = await api_client.get(f"/api/v1/evidence/jobs/{job_id}", headers=hdrs)
        await _record(
            "GET /api/v1/evidence/jobs/{id}",
            (time.perf_counter() - t0) * 1000.0,
            r_poll.status_code == 200,
            True,
        )
        if r_poll.status_code != 200:
            return
        if step_think_seconds > 0:
            await asyncio.sleep(step_think_seconds)

        # 6. Signed PDF/A-3B dossier + PAdES + BSA Sec 63(4) cert pack (tracked under dossier SLA <= 10s [S3.2])
        t0 = time.perf_counter()
        r_report = await api_client.post(f"/api/claims/{claim_id}/report", headers=hdrs, json={})
        await _record(
            "POST /api/claims/{id}/report",
            (time.perf_counter() - t0) * 1000.0,
            r_report.status_code == 200,
            False,
            is_dossier=True,
        )
        if r_report.status_code != 200:
            return

        async with lock:
            completed_sessions += 1

    wall_started = time.perf_counter()
    limits = httpx.Limits(max_connections=max(64, sessions * 2), max_keepalive_connections=max(32, sessions))
    async with httpx.AsyncClient(
        transport=api_transport,
        base_url=base_url,
        verify=_SHARED_SSL_CONTEXT,
        timeout=30.0,
        limits=limits,
    ) as api_client, httpx.AsyncClient(
        verify=_SHARED_SSL_CONTEXT,
        timeout=30.0,
        limits=limits,
    ) as s3_client:
        await asyncio.gather(*[_run_one(i, api_client, s3_client) for i in range(sessions)])

    worker_drain_ms = 0.0
    if process_worker_fn is not None:
        w0 = time.perf_counter()
        await process_worker_fn()
        worker_drain_ms = (time.perf_counter() - w0) * 1000.0

    wall_ms = (time.perf_counter() - wall_started) * 1000.0
    error_rate = failed_requests / max(1, total_requests)
    non_model_p50 = percentile(non_model_latencies, 50)
    non_model_p95 = percentile(non_model_latencies, 95)
    non_model_p99 = percentile(non_model_latencies, 99)
    dossier_p50 = percentile(dossier_latencies, 50)
    dossier_p95 = percentile(dossier_latencies, 95)
    dossier_p99 = percentile(dossier_latencies, 99)

    per_endpoint = {
        ep: {
            "count": len(vals),
            "p50_ms": round(percentile(vals, 50), 2),
            "p95_ms": round(percentile(vals, 95), 2),
            "p99_ms": round(percentile(vals, 99), 2),
        }
        for ep, vals in sorted(endpoint_latencies.items())
    }

    passed = (
        completed_sessions == sessions
        and error_rate < error_rate_budget
        and non_model_p95 <= p95_budget_ms
        and dossier_p95 <= dossier_p95_budget_ms
    )
    return {
        "sessions": sessions,
        "completed_sessions": completed_sessions,
        "total_requests": total_requests,
        "failed_requests": failed_requests,
        "error_rate": round(error_rate, 6),
        "non_model_p50_ms": round(non_model_p50, 2),
        "non_model_p95_ms": round(non_model_p95, 2),
        "non_model_p99_ms": round(non_model_p99, 2),
        "p95_budget_ms": p95_budget_ms,
        "dossier_p50_ms": round(dossier_p50, 2),
        "dossier_p95_ms": round(dossier_p95, 2),
        "dossier_p99_ms": round(dossier_p99, 2),
        "dossier_p95_budget_ms": dossier_p95_budget_ms,
        "error_rate_budget": error_rate_budget,
        "worker_drain_ms": round(worker_drain_ms, 2),
        "wall_ms": round(wall_ms, 2),
        "per_endpoint": per_endpoint,
        "passed": passed,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI 50-Session Load Test Runner")
    parser.add_argument("--sessions", type=int, default=50, help="Concurrent claim sessions to run.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080", help="Target API base URL.")
    parser.add_argument("--token", default="", help="Bearer JWT token for authenticated requests.")
    parser.add_argument("--p95-budget-ms", type=float, default=300.0, help="Non-model API p95 budget (ms).")
    args = parser.parse_args(argv)

    if not args.token:
        print("ERROR: --token is required when running against a live HTTP server.", file=sys.stderr)
        return 2

    report = asyncio.run(
        run_claim_load_sessions(
            sessions=args.sessions,
            base_url=args.base_url,
            token_factory=lambda _i: args.token,
            p95_budget_ms=args.p95_budget_ms,
        )
    )
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
