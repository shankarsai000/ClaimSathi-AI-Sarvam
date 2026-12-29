"""Standalone Async Evidence Worker Process (Stage 2 S2.3 / G-06).

Runs outside HTTP servers:
    python -m app.workers.evidence_worker [--once] [--warmup]

Claims jobs from PostgreSQL `evidence_jobs` using `FOR UPDATE SKIP LOCKED`,
maintains lease heartbeats, fetches immutable objects from S3/MinIO, executes the
5-stage evidence pipeline idempotently (at most one verdict row per `evidence_id`),
and handles exponential backoff + dead-letter queue routing.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import socket
import sys
import time
from typing import Any, Awaitable, Callable, Dict, Optional

from ..config import get_settings
from ..database import (
    close_db_pool,
    get_evidence_verification_by_evidence_id,
    open_db_pool,
    save_evidence_verification_idempotent,
)
from ..evidence.pipeline import get_verification_pipeline
from ..observability import (
    configure_structured_logging,
    extract_trace_context,
    get_current_trace_id,
    get_tracer,
    observe_stage_latency,
    record_cost_entry,
    record_provider_failure,
    record_verdict_metric,
    setup_tracing,
)
from ..storage import get_storage_service
from .queue import claim_next_job, heartbeat_job, mark_job_failed, mark_job_succeeded

logger = logging.getLogger("claimsathi.evidence_worker")

PipelineRunnerFn = Callable[
    [Dict[str, Any], bytes, str, Callable[[str], Awaitable[None]]],
    Awaitable[Dict[str, Any]],
]


class EvidenceWorker:
    """PostgreSQL-backed asynchronous evidence verification worker."""

    def __init__(
        self,
        *,
        worker_id: Optional[str] = None,
        lease_seconds: int = 60,
        poll_interval: float = 0.5,
        base_backoff_seconds: float = 5.0,
        pipeline_runner: Optional[PipelineRunnerFn] = None,
        crash_after_stage: Optional[str] = None,
    ) -> None:
        self.worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
        self.lease_seconds = max(1, int(lease_seconds))
        self.poll_interval = max(0.05, float(poll_interval))
        self.base_backoff_seconds = max(0.1, float(base_backoff_seconds))
        self.pipeline_runner = pipeline_runner
        self.crash_after_stage = crash_after_stage

    def warm_up_models(self) -> None:
        """Warm up local 5-stage pipeline & ML dependencies at worker boot."""
        _ = get_verification_pipeline()
        logger.info("Worker %s initialized evidence pipeline.", self.worker_id)

    async def process_job(self, job: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a claimed job with heartbeat renewal, W3C trace continuity, and single-verdict idempotency."""
        job_id = job["job_id"]
        evidence_id = job["evidence_id"]
        org_id = str(job.get("organisation_id") or "ORG-DEFAULT")
        claim_id = job.get("claim_id")
        payload = job.get("payload") or {}
        stop_hb = asyncio.Event()
        current_stage = "stage1_integrity"
        started = time.perf_counter()
        tracer = get_tracer("claimsathi.evidence_worker")
        parent_ctx = extract_trace_context(job.get("trace_context"))

        async def _heartbeat_loop() -> None:
            interval = max(0.25, self.lease_seconds / 3.0)
            while not stop_hb.is_set():
                try:
                    await asyncio.wait_for(stop_hb.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    await heartbeat_job(
                        job_id,
                        self.worker_id,
                        lease_seconds=self.lease_seconds,
                        current_stage=current_stage,
                    )

        async def _set_stage(stage: str) -> None:
            nonlocal current_stage
            current_stage = stage
            await heartbeat_job(
                job_id,
                self.worker_id,
                lease_seconds=self.lease_seconds,
                current_stage=stage,
            )

        hb_task = asyncio.create_task(_heartbeat_loop())
        with tracer.start_as_current_span(
            "evidence_worker.process_job",
            context=parent_ctx,
            attributes={
                "claimsathi.job_id": job_id,
                "claimsathi.evidence_id": evidence_id,
                "claimsathi.claim_id": str(claim_id or ""),
                "claimsathi.organisation_id": org_id,
                "claimsathi.worker_id": self.worker_id,
            },
        ):
            try:
                # Crash recovery fast-path for vision verification jobs: if verdict already committed, do not duplicate.
                if payload.get("job_kind") != "sarvam_doc_ai":
                    existing = await get_evidence_verification_by_evidence_id(evidence_id)
                    if existing is not None:
                        await mark_job_succeeded(job_id, self.worker_id, existing["id"])
                        observe_stage_latency("vision_worker", time.perf_counter() - started, status="recovered")
                        return {
                            "job_id": job_id,
                            "status": "succeeded",
                            "verification_id": existing["id"],
                            "recovered_existing_verdict": True,
                        }

                storage_bucket = str(payload.get("storage_bucket") or "")
                storage_key = str(payload.get("storage_key") or "")
                if not storage_bucket or not storage_key:
                    raise ValueError(f"Job '{job_id}' missing storage_bucket or storage_key.")

                with tracer.start_as_current_span("evidence_worker.stage1_integrity"):
                    await _set_stage("stage1_integrity")
                    storage = get_storage_service()
                    raw_bytes = await storage.get_object_bytes(storage_bucket, storage_key)
                    server_sha256 = await storage.compute_server_sha256_from_stream(storage_bucket, storage_key)

                if self.crash_after_stage == "stage1_integrity":
                    logger.error("Simulating sudden crash after %s on job %s", self.crash_after_stage, job_id)
                    os._exit(99)

                # Branch for async Sarvam Document AI jobs (reuses evidence_jobs lease & retry queue)
                if payload.get("job_kind") == "sarvam_doc_ai":
                    from ..documents.sarvam_extraction import process_sarvam_doc_ai_job

                    with tracer.start_as_current_span("evidence_worker.sarvam_doc_ai"):
                        doc_result = await process_sarvam_doc_ai_job(
                            job=job,
                            raw_bytes=raw_bytes,
                            original_sha256=server_sha256,
                            set_stage=_set_stage,
                        )
                    await mark_job_succeeded(job_id, self.worker_id, doc_result.sarvam_job_id)
                    return {
                        "job_id": job_id,
                        "status": "succeeded",
                        "job_kind": "sarvam_doc_ai",
                        "sarvam_job_id": doc_result.sarvam_job_id,
                        "sarvam_status": doc_result.sarvam_status,
                        "requires_reviewer_review": doc_result.requires_reviewer_review,
                    }

                if self.pipeline_runner is not None:
                    with tracer.start_as_current_span("evidence_worker.stage3_vision_inference"):
                        result = await self.pipeline_runner(job, raw_bytes, server_sha256, _set_stage)
                else:
                    # S2.9: Re-encode untouched WORM original to clean RGB PNG in DERIVED bucket before ML inference
                    working_copy_bytes: Optional[bytes] = None
                    working_copy_ref: Optional[Dict[str, Any]] = None
                    try:
                        from ..evidence.preprocessing.image_sanitizer import (
                            ImageSecurityError,
                            reencode_clean_rgb_working_copy,
                        )

                        settings = get_settings()
                        clean_png, wc_w, wc_h = await asyncio.to_thread(
                            reencode_clean_rgb_working_copy,
                            raw_bytes,
                            max_pixels=int(settings.max_image_pixels),
                            max_dimension=int(settings.max_image_dimension),
                        )
                        stored_wc = await storage.put_derived_artifact(
                            org_id=org_id,
                            claim_id=str(claim_id or "intake"),
                            artifact_type="working_copy",
                            artifact_id=evidence_id,
                            data_bytes=clean_png,
                            ext="png",
                            content_type="image/png",
                        )
                        working_copy_bytes = clean_png
                        working_copy_ref = {
                            "bucket": stored_wc.bucket,
                            "key": stored_wc.key,
                            "sha256": stored_wc.sha256,
                            "width": wc_w,
                            "height": wc_h,
                        }
                    except ImageSecurityError:
                        # Let Stage 1 record the structured REJECT reason while preserving WORM original
                        working_copy_bytes = None
                        working_copy_ref = None

                    with tracer.start_as_current_span("evidence_worker.stage3_vision_inference"):
                        await _set_stage("stage3_vision_inference")
                        claim_meta_loc = None
                        claim_meta_date = None
                        if claim_id:
                            try:
                                from ..database import get_claim

                                _cobj = await get_claim(claim_id)
                                if _cobj:
                                    claim_meta_loc = _cobj.incident_location
                                    claim_meta_date = _cobj.incident_date
                            except Exception:
                                pass
                        pipeline = get_verification_pipeline()
                        result = await pipeline.verify_bytes(
                            file_bytes=raw_bytes,
                            filename=str(payload.get("filename") or "upload.jpg"),
                            claimed_vehicle_type=str(payload.get("claimed_vehicle_type") or "four_wheeler"),
                            vehicle_make_model=payload.get("vehicle_make_model"),
                            claimed_registration=payload.get("claimed_registration"),
                            persist=False,
                            organisation_id=org_id,
                            created_by_user_id=str(job.get("created_by_user_id") or "USR-100001"),
                            evidence_id=evidence_id,
                            existing_storage_ref={
                                "storage_bucket": storage_bucket,
                                "storage_key": storage_key,
                                "sha256": server_sha256,
                            },
                            working_copy_bytes=working_copy_bytes,
                            working_copy_ref=working_copy_ref,
                            shot_role=payload.get("shot_role"),
                            parent_wide_evidence_id=payload.get("parent_wide_evidence_id"),
                            parent_wide_verified=bool(payload.get("parent_wide_verified", False)),
                            capture_source=str(payload.get("capture_source") or "gallery_upload"),
                            delayed_upload=bool(payload.get("delayed_upload", False)),
                            upload_delay_seconds=payload.get("upload_delay_seconds"),
                            claim_id=claim_id,
                            incident_location=claim_meta_loc,
                            incident_date=claim_meta_date,
                            captured_at_client=payload.get("captured_at_client"),
                            device_user_agent=payload.get("device_user_agent"),
                        )

                result.setdefault("organisation_id", org_id)
                result.setdefault("created_by_user_id", str(job.get("created_by_user_id") or "USR-100001"))
                result["evidence_id"] = evidence_id
                result["storage_bucket"] = storage_bucket
                result["storage_key"] = storage_key

                with tracer.start_as_current_span("evidence_worker.stage5_persist_verdict"):
                    await _set_stage("stage5_persist_verdict")
                    verification_id, inserted_now = await save_evidence_verification_idempotent(result)

                if self.crash_after_stage == "post_verdict_before_ack":
                    logger.error("Simulating crash after verdict write on job %s (verdict=%s)", job_id, verification_id)
                    os._exit(98)

                await mark_job_succeeded(job_id, self.worker_id, verification_id)
                try:
                    from ..ledger import append_ledger_event

                    await append_ledger_event(
                        organisation_id=org_id,
                        claim_id=claim_id,
                        event_type="evidence_verdict",
                        actor_id=self.worker_id,
                        payload={
                            "evidence_id": evidence_id,
                            "verification_id": verification_id,
                            "decision": str(result.get("decision") or "REVIEW"),
                            "sha256": str(result.get("sha256") or server_sha256),
                            "storage_bucket": storage_bucket,
                            "storage_key": storage_key,
                        },
                    )
                except Exception as ledger_exc:
                    logger.warning(
                        "Failed to append evidence_verdict ledger entry for %s: %s",
                        evidence_id,
                        type(ledger_exc).__name__,
                    )
                record_verdict_metric(
                    str(result.get("decision") or "REVIEW"),
                    str(result.get("claimed_vehicle_type") or payload.get("claimed_vehicle_type") or "four_wheeler"),
                )
                observe_stage_latency("vision_worker", time.perf_counter() - started, status="ok")
                active_trace = get_current_trace_id()
                await record_cost_entry(
                    organisation_id=org_id,
                    claim_id=claim_id,
                    stage="vision_worker",
                    provider="local-vision-cpu",
                    model="claimsathi-5stage-pipeline",
                    units=1.0,
                    trace_id=active_trace,
                )
                await record_cost_entry(
                    organisation_id=org_id,
                    claim_id=claim_id,
                    stage="storage",
                    provider="s3-worm-ap-south-1",
                    model="s3-object-lock",
                    units=float(len(raw_bytes)),
                    trace_id=active_trace,
                )
                return {
                    "job_id": job_id,
                    "status": "succeeded",
                    "verification_id": verification_id,
                    "inserted_now": inserted_now,
                }
            except Exception as exc:
                observe_stage_latency("vision_worker", time.perf_counter() - started, status="error")
                record_provider_failure("vision_worker", "local-vision-cpu", type(exc).__name__)
                logger.exception("Worker %s failed processing job %s", self.worker_id, job_id)
                updated = await mark_job_failed(
                    job_id,
                    self.worker_id,
                    f"{type(exc).__name__}: {exc}",
                    base_backoff_seconds=self.base_backoff_seconds,
                )
                return updated or {"job_id": job_id, "status": "failed_retryable", "last_error": str(exc)}
            finally:
                stop_hb.set()
                try:
                    await hb_task
                except Exception:
                    pass

    async def run_once(self) -> Optional[Dict[str, Any]]:
        """Claim and process a single ready job if available."""
        job = await claim_next_job(self.worker_id, lease_seconds=self.lease_seconds)
        if job is None:
            return None
        return await self.process_job(job)

    async def run_forever(self, stop_event: Optional[asyncio.Event] = None) -> None:
        """Poll `evidence_jobs` until stop_event is set."""
        stopper = stop_event or asyncio.Event()
        while not stopper.is_set():
            processed = await self.run_once()
            if processed is None:
                try:
                    await asyncio.wait_for(stopper.wait(), timeout=self.poll_interval)
                except asyncio.TimeoutError:
                    continue


async def _async_main(args: argparse.Namespace) -> int:
    configure_structured_logging(level=logging.INFO)
    setup_tracing(service_name="claimsathi-worker")
    settings = get_settings()
    settings.validate_production_configuration()

    await open_db_pool()
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError):
                pass

    try:
        worker = EvidenceWorker(
            worker_id=args.worker_id,
            lease_seconds=args.lease_seconds,
            poll_interval=args.poll_interval,
            base_backoff_seconds=args.base_backoff,
            crash_after_stage=args.crash_after_stage,
        )
        if args.warmup:
            worker.warm_up_models()
        if args.once:
            await worker.run_once()
        else:
            await worker.run_forever(stop_event=stop_event)
        return 0
    finally:
        await close_db_pool()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ClaimSathi AI Async Evidence Worker")
    parser.add_argument("--once", action="store_true", help="Process at most one ready job and exit.")
    parser.add_argument("--warmup", action="store_true", help="Warm up vision pipeline models on startup.")
    parser.add_argument("--worker-id", default=None, help="Explicit worker identifier.")
    parser.add_argument("--lease-seconds", type=int, default=60, help="Job lease timeout in seconds.")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Queue poll interval in seconds.")
    parser.add_argument("--base-backoff", type=float, default=5.0, help="Base retry backoff in seconds.")
    parser.add_argument(
        "--crash-after-stage",
        default=None,
        choices=("stage1_integrity", "post_verdict_before_ack"),
        help="Testing hook to simulate abrupt process crash after a stage.",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    sys.exit(main())
