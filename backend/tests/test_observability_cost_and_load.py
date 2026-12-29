"""Observability, Distributed Tracing, PII-Scrubbed Logs, Cost Ledger & 50-Session Load Tests [S2.10][G-17].

Validates:
1. Single 32-hex W3C `trace_id` connects HTTP API -> PostgreSQL -> `evidence_jobs.trace_context`
   -> `EvidenceWorker` -> outbound `httpx` provider call -> `outbox_events.trace_context`
   -> `OutboxDispatcher`.
2. Structured JSON logger emits valid JSON containing `trace_id` and yields **0 regex hits**
   across Indian phones, emails, plates, policy numbers, bank accounts, IFSC, DL, JWTs, cookies,
   Bearer headers, and API keys.
3. `claim_cost_ledger` accurately sums multi-stage INR costs, enforces RBAC & org RLS via
   `GET /api/v1/admin/cost-metrics`, and Prometheus `GET /metrics` exposes histograms, queue depths,
   provider failures, verdict mix, and cost counters.
4. 50 concurrent end-to-end claim sessions meet SLA budgets: non-model API `p95 <= 300ms` and
   error rate `< 0.5%`.
"""

from __future__ import annotations

import asyncio
import gc
import importlib.util
import io
import json
import logging
import re
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.auth import create_access_token
from app.config import get_settings
from app.database import close_db_pool, get_db_tx, init_db, open_db_pool
from app.integrations.outbox import OutboxDispatcher, get_outbox_event_by_id
from app.main import app
from app.observability import (
    PiiScrubbingFilter,
    PiiScrubbingJsonFormatter,
    get_tracer,
    install_in_memory_span_exporter,
    record_cost_entry,
    record_provider_failure,
    record_verdict_metric,
)
from app.observability.tracing import disable_in_memory_span_exporter
from app.workers.evidence_worker import EvidenceWorker
from app.workers.queue import get_job_by_id

REPO_ROOT = Path(__file__).resolve().parents[2]
LOAD_RUNNER_PATH = REPO_ROOT / "tests" / "load" / "run_load_test.py"

transport = ASGITransport(app=app)


def _load_run_claim_load_sessions():
    spec = importlib.util.spec_from_file_location("run_load_test", LOAD_RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.run_claim_load_sessions


def _headers(user_id: str = "USR-100001", role: str = "claimant", org_id: str = "ORG-DEFAULT") -> dict[str, str]:
    token = create_access_token(
        customer_id=user_id,
        email=f"{user_id.lower()}@claimsathi.in",
        name=user_id,
        role=role,
        org_id=org_id,
    )
    return {"Authorization": f"Bearer {token}"}


def _make_jpeg_bytes(color: tuple[int, int, int] = (120, 80, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def setup_test_db():
    asyncio.run(init_db())
    yield


@pytest.mark.asyncio
async def test_e2e_trace_propagation_single_trace_id():
    """One 32-hex W3C trace_id must propagate from API -> evidence_jobs -> worker -> httpx -> outbox."""
    exporter = install_in_memory_span_exporter()
    exporter.clear()
    try:
        seed_trace_id = uuid4().hex
        seed_span_id = uuid4().hex[:16]
        traceparent = f"00-{seed_trace_id}-{seed_span_id}-01"
        hdrs = {**_headers("USR-100001", "claimant", "ORG-DEFAULT"), "traceparent": traceparent}
        img_bytes = _make_jpeg_bytes()
        captured_outbound_traceparent: dict[str, str] = {}

        async def _mock_provider_handler(request: httpx.Request) -> httpx.Response:
            captured_outbound_traceparent["value"] = request.headers.get("traceparent", "")
            return httpx.Response(200, json={"ok": True})

        async with AsyncClient(transport=transport, base_url="http://test") as client:
            # Clean pending jobs so run_once picks our traced job deterministically
            async with get_db_tx() as conn:
                await conn.execute("DELETE FROM evidence_jobs WHERE status IN ('queued', 'failed_retryable')")

            # 1. Create claim
            claim_resp = await client.post(
                "/api/claims/",
                headers=hdrs,
                json={
                    "policy_reference": f"POL-TRACE-{uuid4().hex[:6]}",
                    "incident_location": "Bengaluru",
                    "incident_date": "2026-12-20",
                    "vehicle_type": "car",
                    "damage_description": "Front bumper crack trace test",
                    "transcript": "My car bumper cracked in Bengaluru.",
                },
            )
            assert claim_resp.status_code == 201
            assert claim_resp.headers.get("X-Trace-Id") == seed_trace_id
            claim_id = claim_resp.json()["id"]

            # 2. Upload intent + direct S3 PUT + confirm
            intent_resp = await client.post(
                "/api/v1/evidence/upload-intent",
                headers=hdrs,
                json={
                    "claim_id": claim_id,
                    "filename": "trace_sample.jpg",
                    "content_type": "image/jpeg",
                    "max_bytes": 5 * 1024 * 1024,
                },
            )
            assert intent_resp.status_code == 200
            intent = intent_resp.json()

            async with httpx.AsyncClient(timeout=15.0) as s3_client:
                put_resp = await s3_client.put(
                    intent["upload_url"],
                    content=img_bytes,
                    headers={"Content-Type": "image/jpeg"},
                )
                assert put_resp.status_code in (200, 204)

            confirm_resp = await client.post(
                f"/api/v1/evidence/{intent['evidence_id']}/confirm",
                headers=hdrs,
                json={"claimed_vehicle_type": "four_wheeler"},
            )
            assert confirm_resp.status_code == 202
            job_id = confirm_resp.json()["job_id"]

            job_row = await get_job_by_id(job_id)
            assert job_row is not None
            assert seed_trace_id in str(job_row["trace_context"].get("traceparent", ""))

            # 3. Worker executes job with mocked outbound httpx provider call
            async def _traced_runner(job, raw_bytes, server_sha, set_stage):
                await set_stage("stage3_vision_inference")
                from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

                async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_provider_handler)) as prov_client:
                    HTTPXClientInstrumentor.instrument_client(prov_client)
                    await prov_client.post("https://provider.local/v1/inspect", json={"sha": server_sha})
                return {
                    "id": f"EV-{uuid4().hex[:8].upper()}",
                    "evidence_id": job["evidence_id"],
                    "filename": job["payload"].get("filename", "trace_sample.jpg"),
                    "sha256": server_sha,
                    "phash": "0" * 16,
                    "claimed_vehicle_type": "four_wheeler",
                    "detected_vehicle_category": "four_wheeler",
                    "vehicle_category_mismatch": False,
                    "spoof_risk": 0.04,
                    "predicted_spoof_class": "clean_real",
                    "vehicle_detected": True,
                    "decision": "PASS",
                    "damage_count": 0,
                    "context_valid": True,
                    "reasons": [],
                    "cost_estimate": {"estimate_status": "estimated", "total_estimated_inr": 0, "line_items": []},
                    "stage_results": {"stage1_integrity": {"stage1_passed": True, "sha256": server_sha}},
                    "processing_time_ms": 5.0,
                    "created_at": "2026-12-20T00:00:00+00:00",
                }

            worker = EvidenceWorker(worker_id="trace-worker", pipeline_runner=_traced_runner)
            worker_res = await worker.run_once()
            assert worker_res is not None
            assert worker_res["status"] == "succeeded", f"Worker failed: {worker_res}"
            assert seed_trace_id in captured_outbound_traceparent.get("value", "")

            # 4. Generate dossier & enqueue outbox submission -> dispatch
            report_resp = await client.post(f"/api/claims/{claim_id}/report", headers=hdrs, json={})
            assert report_resp.status_code == 200

            sub_resp = await client.post(
                f"/api/v1/claims/{claim_id}/submit-insurer",
                headers=hdrs,
                json={"recipient": "DEMO_INSURER_A"},
            )
            assert sub_resp.status_code == 202
            outbox_id = sub_resp.json()["outbox_id"]

            outbox_row = await get_outbox_event_by_id(outbox_id)
            assert outbox_row is not None
            assert seed_trace_id in str(outbox_row["trace_context"].get("traceparent", ""))

            dispatcher = OutboxDispatcher(worker_id="trace-outbox-worker")
            dispatched = await dispatcher.dispatch_event_by_id(outbox_id)
            assert dispatched is not None
            assert dispatched["status"] == "dispatched"

        # 5. Verify ALL spans recorded across the lifecycle share ONE identical trace_id
        spans = exporter.get_finished_spans()
        span_names = {s.name for s in spans}
        assert "evidence_worker.process_job" in span_names
        assert "outbox.dispatch_insurer_submission" in span_names
        assert any("inspect" in n.lower() or n.upper() == "POST" for n in span_names), f"Missing httpx span: {span_names}"

        relevant_spans = [
            s for s in spans
            if s.name in ("evidence_worker.process_job", "outbox.dispatch_insurer_submission")
            or s.name.startswith("evidence_worker.")
            or s.name.upper() in ("POST", "GET")
        ]
        assert len(relevant_spans) >= 4
        trace_ids = {format(s.context.trace_id, "032x") for s in relevant_spans}
        assert trace_ids == {seed_trace_id}, f"Expected single trace_id {seed_trace_id}, got {trace_ids}"
    finally:
        disable_in_memory_span_exporter()


def test_pii_scrubbing_json_logger_zero_hits():
    """Structured JSON logs containing seeded PII & secrets must yield 0 regex scanner hits."""
    buffer = io.StringIO()
    handler = logging.StreamHandler(buffer)
    handler.addFilter(PiiScrubbingFilter())
    handler.setFormatter(PiiScrubbingJsonFormatter())

    test_logger = logging.getLogger("claimsathi.test_pii_scrubber")
    test_logger.setLevel(logging.INFO)
    test_logger.propagate = False
    test_logger.handlers.clear()
    test_logger.addHandler(handler)

    seeded_secrets = {
        "phone": "+91 9876543210",
        "email": "rahul.sharma@example.com",
        "plate_std": "KA-01-MJ-2026",
        "plate_bh": "22BH1234AA",
        "policy": "POL-HDFC-98765432",
        "bank_acct": "12345678901234",
        "ifsc": "HDFC0001234",
        "dl": "KA01 20201234567",
        "jwt": "eyJhbGciOiJFZERTQSIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJVU1ItMTAwMDAxIn0.signaturePayloadXYZ123",
        "refresh_cookie": "superSecretRefreshCookieValue99",
        "csrf_cookie": "superSecretCsrfValue88",
        "gemini_key": "AIzaSyDTestSecretKeyValue1234567890abcd",
        "groq_key": "gsk_TestGroqSecretKey1234567890abcdef",
    }

    tracer = get_tracer("claimsathi.test")
    with tracer.start_as_current_span("pii_log_test") as span:
        expected_tid = format(span.get_span_context().trace_id, "032x")
        test_logger.info(
            "User %s (%s) plate=%s bh=%s policy=%s Account No: %s IFSC=%s DL=%s "
            "Authorization: Bearer %s Cookie: claimsathi_refresh_token=%s; claimsathi_csrf=%s "
            "gemini=%s groq=%s",
            seeded_secrets["phone"],
            seeded_secrets["email"],
            seeded_secrets["plate_std"],
            seeded_secrets["plate_bh"],
            seeded_secrets["policy"],
            seeded_secrets["bank_acct"],
            seeded_secrets["ifsc"],
            seeded_secrets["dl"],
            seeded_secrets["jwt"],
            seeded_secrets["refresh_cookie"],
            seeded_secrets["csrf_cookie"],
            seeded_secrets["gemini_key"],
            seeded_secrets["groq_key"],
            extra={
                "claim_id": "CS-2026-000999",
                "user_phone": seeded_secrets["phone"],
                "nested": {
                    "email": seeded_secrets["email"],
                    "token": seeded_secrets["jwt"],
                    "note": f"Retry for {seeded_secrets['plate_std']} with {seeded_secrets['gemini_key']}",
                },
            },
        )
        try:
            raise RuntimeError(f"Failed for {seeded_secrets['email']} key={seeded_secrets['groq_key']}")
        except RuntimeError:
            test_logger.exception("Caught provider error for %s", seeded_secrets["policy"])

    raw_output = buffer.getvalue()
    lines = [ln for ln in raw_output.splitlines() if ln.strip()]
    assert len(lines) == 2

    parsed_first = json.loads(lines[0])
    assert parsed_first["trace_id"] == expected_tid
    assert parsed_first["claim_id"] == "CS-2026-000999"
    assert parsed_first["user_phone"] == "[REDACTED_FIELD]"
    assert parsed_first["nested"]["email"] == "[REDACTED_FIELD]"
    assert parsed_first["nested"]["token"] == "[REDACTED_FIELD]"

    # Independent strict regex PII/secret scanner across ALL emitted JSON bytes
    scanner_patterns = {
        "phone": r"(?:\+91[-\s]?)?9876543210",
        "email": r"rahul\.sharma@example\.com",
        "plate_std": r"KA-01-MJ-2026",
        "plate_bh": r"22BH1234AA",
        "policy": r"POL-HDFC-98765432",
        "bank_acct": r"12345678901234",
        "ifsc": r"HDFC0001234",
        "dl": r"KA01\s+20201234567",
        "jwt": r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+",
        "refresh_cookie": r"superSecretRefreshCookieValue99",
        "csrf_cookie": r"superSecretCsrfValue88",
        "gemini_key": r"AIzaSyD[A-Za-z0-9_\-]+",
        "groq_key": r"gsk_[A-Za-z0-9_\-]+",
    }
    hits = {name: pat for name, pat in scanner_patterns.items() if re.search(pat, raw_output)}
    assert hits == {}, f"PII/secret leaks found in JSON logs: {hits}\nRaw:\n{raw_output}"


@pytest.mark.asyncio
async def test_claim_cost_ledger_aggregation_rbac_rls_and_prometheus_metrics():
    """claim_cost_ledger sums accurately, enforces RBAC/RLS, and /metrics exposes all series."""
    async with get_db_tx() as conn:
        await conn.execute(
            """
            INSERT INTO organisations (id, name, org_type, status, created_at)
            VALUES ('ORG-COST-B', 'Cost Isolation Org B', 'insurer', 'active', '2026-12-20T00:00:00+00:00')
            ON CONFLICT (id) DO NOTHING
            """
        )

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        claim_resp = await client.post(
            "/api/claims/",
            headers=_headers("USR-100001", "claimant", "ORG-DEFAULT"),
            json={
                "policy_reference": f"POL-COST-{uuid4().hex[:6]}",
                "incident_location": "Mumbai",
                "incident_date": "2026-12-20",
                "vehicle_type": "car",
                "damage_description": "Door dent cost ledger test",
                "transcript": "My car door got dented in Mumbai.",
            },
        )
        assert claim_resp.status_code == 201
        claim_id = claim_resp.json()["id"]

        seeded_trace = uuid4().hex
        stage_entries = [
            ("stt", "sarvam-saaras-v4", "saaras:v4", 20.0, "0.017000"),          # 0.340000
            ("llm_slots", "sarvam-105b", "sarvam-105b", 500.0, "0.000021"),      # 0.010500
            ("tts", "sarvam-bulbul-v4-flash", "bulbul:v4-flash", 100.0, "0.001275"),  # 0.127500
            ("vision_worker", "local-vision-cpu", "5stage-v1", 1.0, "0.212500"), # 0.212500
            ("storage", "s3-worm-ap-south-1", "s3", 1000.0, "0.000002"),         # 0.002000
            ("sms_whatsapp", "whatsapp-utility", "wa-v1", 1.0, "0.550000"),      # 0.550000
            ("digilocker", "digilocker-api", "dl-v1", 1.0, "1.500000"),          # 1.500000
        ]
        for stage, prov, model, units, rate in stage_entries:
            rec = await record_cost_entry(
                organisation_id="ORG-DEFAULT",
                claim_id=claim_id,
                stage=stage,
                provider=prov,
                model=model,
                units=units,
                unit_cost_inr=rate,
                trace_id=seeded_trace,
                raise_on_error=True,
            )
            assert rec is not None

        # Seed an isolated Org B entry that Org A admin MUST NOT see
        await record_cost_entry(
            organisation_id="ORG-COST-B",
            claim_id=None,
            stage="sms_whatsapp",
            provider="whatsapp-utility",
            model="wa-v1",
            units=10.0,
            unit_cost_inr="0.550000",
            trace_id=uuid4().hex,
            raise_on_error=True,
        )

        # RBAC: unauthenticated 401, claimant 403, org_admin/auditor_readonly 200
        assert (await client.get("/api/v1/admin/cost-metrics")).status_code == 401
        assert (
            await client.get(
                "/api/v1/admin/cost-metrics",
                headers=_headers("USR-100001", "claimant", "ORG-DEFAULT"),
            )
        ).status_code == 403

        admin_hdrs = _headers("USR-ADMIN-A", "org_admin", "ORG-DEFAULT")
        cross_org_resp = await client.get(
            "/api/v1/admin/cost-metrics?organisation_id=ORG-COST-B",
            headers=admin_hdrs,
        )
        assert cross_org_resp.status_code == 403

        metrics_resp = await client.get(
            f"/api/v1/admin/cost-metrics?claim_id={claim_id}",
            headers=admin_hdrs,
        )
        assert metrics_resp.status_code == 200
        body = metrics_resp.json()
        assert body["organisation_id"] == "ORG-DEFAULT"
        assert body["claims_metered"] == 1
        assert abs(body["total_cost_inr"] - 2.7425) < 1e-6
        assert len(body["by_stage"]) == 7
        assert body["by_claim"][0]["claim_id"] == claim_id
        assert seeded_trace in body["by_claim"][0]["trace_ids"]

        # Confirm Org A unfiltered query never leaks ORG-COST-B entries
        unfiltered = (await client.get("/api/v1/admin/cost-metrics", headers=admin_hdrs)).json()
        assert all(e["organisation_id"] == "ORG-DEFAULT" for e in unfiltered["recent_entries"])

        # Auditor read-only can view dashboard
        auditor_resp = await client.get(
            f"/api/v1/admin/cost-metrics?claim_id={claim_id}",
            headers=_headers("USR-AUD-A", "auditor_readonly", "ORG-DEFAULT"),
        )
        assert auditor_resp.status_code == 200

        # Prometheus /metrics endpoint exposes all required metric families
        # Update provider failure label to Sarvam
        record_provider_failure("stt", "sarvam-saaras-v4", "timeout_test")
        record_verdict_metric("PASS", "four_wheeler")
        prom_resp = await client.get("/metrics")
        assert prom_resp.status_code == 200
        prom_text = prom_resp.text
        for expected_metric in (
            "claimsathi_stage_latency_seconds",
            "claimsathi_http_request_duration_seconds",
            "claimsathi_evidence_queue_depth",
            "claimsathi_outbox_queue_depth",
            "claimsathi_provider_failures_total",
            "claimsathi_evidence_verdicts_total",
            "claimsathi_cost_inr_total",
        ):
            assert expected_metric in prom_text, f"Missing Prometheus metric '{expected_metric}'"


@pytest.mark.asyncio
async def test_50_concurrent_claim_sessions_meet_sla_budgets():
    """50 concurrent claim sessions must pass with non-model API p95 <= 300ms and error rate < 0.5%."""
    settings = get_settings()
    prev_min, prev_max = settings.db_pool_min_size, settings.db_pool_max_size
    settings.db_pool_min_size = 8
    settings.db_pool_max_size = 32
    await close_db_pool()
    await open_db_pool()

    run_claim_load_sessions = _load_run_claim_load_sessions()
    user_tokens = [
        create_access_token(
            customer_id="USR-100001",
            email="rahul.sharma@claimsathi.in",
            name="Rahul Sharma",
            role="claimant",
            org_id="ORG-DEFAULT",
        )
        for _ in range(50)
    ]

    async def _fast_runner(job, raw_bytes, server_sha, set_stage):
        await set_stage("stage3_vision_inference")
        return {
            "id": f"EV-{uuid4().hex[:8].upper()}",
            "evidence_id": job["evidence_id"],
            "filename": job["payload"].get("filename", "load.jpg"),
            "sha256": server_sha,
            "phash": "0" * 16,
            "claimed_vehicle_type": "four_wheeler",
            "detected_vehicle_category": "four_wheeler",
            "vehicle_category_mismatch": False,
            "spoof_risk": 0.04,
            "predicted_spoof_class": "clean_real",
            "vehicle_detected": True,
            "decision": "PASS",
            "damage_count": 0,
            "context_valid": True,
            "reasons": [],
            "cost_estimate": {"estimate_status": "estimated", "total_estimated_inr": 0, "line_items": []},
            "stage_results": {"stage1_integrity": {"stage1_passed": True, "sha256": server_sha}},
            "processing_time_ms": 5.0,
            "created_at": "2026-12-20T00:00:00+00:00",
        }

    async def _drain_worker() -> None:
        async def _worker_loop(wid: int) -> None:
            worker = EvidenceWorker(worker_id=f"load-worker-{wid}", pipeline_runner=_fast_runner)
            for _ in range(60):
                res = await worker.run_once()
                if res is None:
                    break

        await asyncio.gather(*[_worker_loop(w) for w in range(4)])

    try:
        async with get_db_tx() as conn:
            await conn.execute("DELETE FROM evidence_jobs WHERE status IN ('queued', 'failed_retryable')")

        # Warm up 1 full claim session (routes, SSL context, pool sockets, JIT) before timing
        await run_claim_load_sessions(
            sessions=1,
            base_url="http://test",
            api_transport=transport,
            token_factory=lambda _idx: user_tokens[0],
            process_worker_fn=_drain_worker,
            p95_budget_ms=10000.0,
            error_rate_budget=0.01,
            arrival_stagger_seconds=0.0,
            step_think_seconds=0.0,
        )
        async with get_db_tx() as conn:
            await conn.execute("DELETE FROM evidence_jobs WHERE status IN ('queued', 'failed_retryable')")
        gc.collect()

        report = await run_claim_load_sessions(
            sessions=50,
            base_url="http://test",
            api_transport=transport,
            token_factory=lambda idx: user_tokens[idx],
            process_worker_fn=_drain_worker,
            p95_budget_ms=300.0,
            error_rate_budget=0.005,
            arrival_stagger_seconds=0.20,
            step_think_seconds=1.0,
        )
        print("50-Session Load Report:", json.dumps(report))
        assert report["completed_sessions"] == 50, f"Incomplete sessions: {report}"
        assert report["error_rate"] < 0.005, f"Error rate exceeded 0.5%: {report}"
        assert report["non_model_p95_ms"] <= 300.0, f"Non-model API p95 exceeded 300ms: {report}"
        assert report["dossier_p95_ms"] <= 10000.0, f"Signed dossier p95 exceeded 10000ms: {report}"
    finally:
        settings.db_pool_min_size = prev_min
        settings.db_pool_max_size = prev_max
        await close_db_pool()
