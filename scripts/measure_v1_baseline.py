#!/usr/bin/env python3
"""
ClaimSathi AI — Phase 2 Stage 0 Baseline Benchmark ([S0.2][G-02]).

Measures observed p50 / p95 HTTP endpoint latencies across core intake, auth,
evidence screening, and dossier export endpoints using an isolated temporary SQLite
database and offline local cognitive NLU (`local-cognitive`, external LLM keys cleared).

Usage:
  python scripts/measure_v1_baseline.py
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
SAMPLE_IMAGE = (
    REPO_ROOT
    / "ml"
    / "datasets"
    / "claimsathi_local_test_samples"
    / "01_genuine_pass"
    / "genuine_car_01.jpg"
)


def percentile_ms(samples: List[float], pct: float) -> float:
    """Compute linear-interpolated percentile (e.g. pct=50 or pct=95) in milliseconds."""
    if not samples:
        return 0.0
    ordered = sorted(float(x) for x in samples)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 2)
    frac = rank - lo
    val = ordered[lo] + frac * (ordered[hi] - ordered[lo])
    return round(val, 2)


def summarize_timings(samples: List[float]) -> Dict[str, Any]:
    """Return min, p50, p95, max, mean, and sample count in milliseconds."""
    return {
        "n": len(samples),
        "min_ms": round(min(samples), 2) if samples else 0.0,
        "p50_ms": percentile_ms(samples, 50),
        "p95_ms": percentile_ms(samples, 95),
        "max_ms": round(max(samples), 2) if samples else 0.0,
        "mean_ms": round(statistics.mean(samples), 2) if samples else 0.0,
    }


async def run_benchmark() -> Dict[str, Any]:
    """Execute isolated endpoint latency benchmark against FastAPI ASGI transport."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_db = Path(tmp_dir) / "baseline_bench.db"
        os.environ["CLAIMSATHI_DB_PATH"] = str(tmp_db)
        # Force deterministic local cognitive NLU without network latency or external spend
        os.environ["SARVAM_API_KEY"] = ""
        os.environ["SARVAM_ENABLED"] = "false"

        if str(BACKEND_DIR) not in sys.path:
            sys.path.insert(0, str(BACKEND_DIR))

        from httpx import ASGITransport, AsyncClient
        from app.config import get_settings
        from app.database import init_db
        from app.main import app

        get_settings.cache_clear()
        await init_db()

        transport = ASGITransport(app=app)
        results: Dict[str, Any] = {}
        created_report_files: List[Path] = []

        async with AsyncClient(transport=transport, base_url="http://benchmark") as client:
            # 1. GET /api/health (1 warmup + 20 timed)
            r = await client.get("/api/health")
            assert r.status_code == 200
            t_health: List[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.get("/api/health")
                t_health.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
            results["GET /api/health"] = summarize_timings(t_health)

            # 2. POST /api/auth/login (1 warmup + 20 timed)
            login_payload = {"identifier": "USR-100001", "password": "Rahul@2026"}
            r = await client.post("/api/auth/login", json=login_payload)
            assert r.status_code == 200, r.text
            token = r.json()["access_token"]
            auth_headers = {"Authorization": f"Bearer {token}"}
            t_login: List[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.post("/api/auth/login", json=login_payload)
                t_login.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
            results["POST /api/auth/login"] = summarize_timings(t_login)

            # 3. POST /api/claims/ (1 warmup + 20 timed)
            claim_payload = {
                "policy_reference": "KA-01-MJ-4412",
                "claimed_registration": "KA-01-MJ-4412",
                "incident_location": "Indiranagar, Bengaluru",
                "incident_date": "2026-12-01",
                "vehicle_type": "bike",
                "vehicle_make_model": "Bajaj Pulsar 220",
                "claimed_vehicle_type": "two_wheeler",
                "damage_description": "Front fairing scratched and headlamp cracked",
                "transcript": "My Bajaj Pulsar 220 bike was damaged near Indiranagar.",
            }
            r = await client.post("/api/claims/", json=claim_payload, headers=auth_headers)
            assert r.status_code == 201
            benchmark_claim_id = r.json()["id"]
            t_create: List[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.post("/api/claims/", json=claim_payload, headers=auth_headers)
                t_create.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 201
            results["POST /api/claims/"] = summarize_timings(t_create)

            # 4. POST /api/claims/extract-text (local-cognitive mode, 1 warmup + 20 timed)
            extract_payload = {
                "text": "My Bajaj Pulsar 220 bike KA-01-MJ-4412 met with an accident yesterday in Indiranagar and front headlight is broken.",
                "language": "en-IN",
            }
            r = await client.post("/api/claims/extract-text", json=extract_payload)
            assert r.status_code == 200
            t_extract: List[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.post("/api/claims/extract-text", json=extract_payload)
                t_extract.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
            results["POST /api/claims/extract-text (local-cognitive)"] = summarize_timings(t_extract)

            # 5. POST /api/v1/evidence/verify (1 cold load + 5 warm inline CPU inferences; immediate cleanup)
            assert SAMPLE_IMAGE.exists(), f"Missing sample image: {SAMPLE_IMAGE}"
            img_bytes = SAMPLE_IMAGE.read_bytes()
            t0 = time.perf_counter()
            cold_resp = await client.post(
                "/api/v1/evidence/verify",
                files={"file": (SAMPLE_IMAGE.name, img_bytes, "image/jpeg")},
                data={"claimed_vehicle_type": "four_wheeler"},
            )
            cold_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            assert cold_resp.status_code == 200
            await client.delete(f"/api/v1/evidence/{cold_resp.json()['id']}/dpdp-erase", headers=auth_headers)

            t_verify: List[float] = []
            for _ in range(5):
                t0 = time.perf_counter()
                resp = await client.post(
                    "/api/v1/evidence/verify",
                    files={"file": (SAMPLE_IMAGE.name, img_bytes, "image/jpeg")},
                    data={"claimed_vehicle_type": "four_wheeler"},
                )
                t_verify.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
                await client.delete(f"/api/v1/evidence/{resp.json()['id']}/dpdp-erase", headers=auth_headers)
            verify_summary = summarize_timings(t_verify)
            verify_summary["cold_first_call_ms"] = cold_ms
            results["POST /api/v1/evidence/verify (1-photo inline CPU)"] = verify_summary

            # 6. POST /api/claims/{id}/report (1 warmup + 20 timed)
            r = await client.post(f"/api/claims/{benchmark_claim_id}/report", headers=auth_headers)
            assert r.status_code == 200
            if r.json().get("pdf_storage_path"):
                created_report_files.append(Path(r.json()["pdf_storage_path"]))
            t_report: List[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.post(f"/api/claims/{benchmark_claim_id}/report", headers=auth_headers)
                t_report.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
                pdf_p = resp.json().get("pdf_storage_path")
                if pdf_p:
                    created_report_files.append(Path(pdf_p))
            results["POST /api/claims/{id}/report"] = summarize_timings(t_report)

            # 7. GET /api/claims/{id}/report/pdf (1 warmup + 20 timed)
            r = await client.get(f"/api/claims/{benchmark_claim_id}/report/pdf", headers=auth_headers)
            assert r.status_code == 200
            t_pdf: List[float] = []
            for _ in range(20):
                t0 = time.perf_counter()
                resp = await client.get(f"/api/claims/{benchmark_claim_id}/report/pdf", headers=auth_headers)
                t_pdf.append((time.perf_counter() - t0) * 1000.0)
                assert resp.status_code == 200
            results["GET /api/claims/{id}/report/pdf"] = summarize_timings(t_pdf)

        for p in created_report_files:
            try:
                if p.exists():
                    p.unlink()
            except Exception:
                pass

        return results


def main() -> int:
    summary = asyncio.run(run_benchmark())
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
