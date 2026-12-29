"""Transactional Outbox & Reliable Dispatcher for Insurer Submissions [S2.6][G-09]."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from uuid import UUID, uuid4

import asyncpg

from ..claims.state_machine import (
    TERMINAL_CLAIM_STATES,
    normalize_claim_status,
    transition_claim_status,
)
from ..database import close_db_pool, get_db_tx, init_db, open_db_pool
from ..models import ClaimStatus
from ..observability import (
    extract_trace_context,
    get_tracer,
    inject_trace_context,
    observe_stage_latency,
    record_provider_failure,
)
from ..schemas import validate_canonical_dossier
from .adapter import get_adapter

# Ensure built-in mock adapters register when outbox loads standalone
from . import mock_adapter as _mock_adapter  # noqa: F401

logger = logging.getLogger("claimsathi.outbox")


def _outbox_row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    raw_payload = row["payload_json"]
    if isinstance(raw_payload, str):
        payload = json.loads(raw_payload or "{}")
    elif isinstance(raw_payload, dict):
        payload = dict(raw_payload)
    else:
        payload = {}
    raw_trace = row["trace_context"] if "trace_context" in row.keys() else None
    if isinstance(raw_trace, str):
        trace_ctx = json.loads(raw_trace or "{}")
    elif isinstance(raw_trace, dict):
        trace_ctx = dict(raw_trace)
    else:
        trace_ctx = {}
    return {
        "outbox_id": str(row["outbox_id"]),
        "organisation_id": row["organisation_id"],
        "aggregate_id": row["aggregate_id"],
        "event_type": row["event_type"],
        "recipient_adapter": row["recipient_adapter"],
        "idempotency_key": row["idempotency_key"],
        "payload": payload,
        "trace_context": trace_ctx,
        "status": row["status"],
        "attempts": int(row["attempts"]),
        "max_attempts": int(row["max_attempts"]),
        "next_attempt_at": row["next_attempt_at"].isoformat() if row["next_attempt_at"] else None,
        "locked_by": row["locked_by"],
        "lease_expires_at": row["lease_expires_at"].isoformat() if row["lease_expires_at"] else None,
        "last_error": row["last_error"],
        "submission_id": row["submission_id"],
        "external_reference": row["external_reference"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


async def enqueue_claim_submission_outbox(
    *,
    claim_id: str,
    organisation_id: str,
    recipient_adapter: str,
    canonical_payload: Dict[str, Any],
    idempotency_key: str,
    actor_id: str,
    actor_role: str = "claimant",
    max_attempts: int = 5,
    expected_current_state: Optional[str | ClaimStatus] = None,
    trace_context: Optional[Dict[str, str]] = None,
) -> tuple[Dict[str, Any], bool]:
    """
    Validate Canonical Dossier v1.0.0 and atomically:
    1) transition `claims.status -> queued_for_submission`
    2) insert an `outbox_events` record
    inside ONE PostgreSQL transaction. Returns `(outbox_dict, created_now)`.
    """
    # Validate adapter exists & canonical payload conforms to Draft 2020-12 schema before opening tx
    get_adapter(recipient_adapter)
    validated_canonical = validate_canonical_dossier(canonical_payload)

    now = datetime.now(timezone.utc)
    outbox_uuid = uuid4()
    payload_str = json.dumps(validated_canonical, sort_keys=True)
    effective_trace_ctx = trace_context if trace_context is not None else inject_trace_context()
    trace_ctx_str = json.dumps(effective_trace_ctx or {}, sort_keys=True)
    safe_max_attempts = max(1, int(max_attempts))

    async with get_db_tx() as conn:
        existing = await conn.fetchrow(
            "SELECT * FROM outbox_events WHERE idempotency_key = $1",
            idempotency_key,
        )
        if existing:
            return _outbox_row_to_dict(existing), False

        await transition_claim_status(
            conn,
            claim_id,
            ClaimStatus.QUEUED_FOR_SUBMISSION,
            actor_id=actor_id,
            actor_role=actor_role,
            reason=f"Queued canonical dossier submission to adapter '{recipient_adapter}' (key={idempotency_key})",
            expected_current_state=expected_current_state,
            extra_updates={"insurer_submission_status": "queued"},
            title=f"Queued for Insurer Submission ({recipient_adapter})",
        )

        row = await conn.fetchrow(
            """
            INSERT INTO outbox_events (
                outbox_id, organisation_id, aggregate_id, event_type,
                recipient_adapter, idempotency_key, payload_json, trace_context, status,
                attempts, max_attempts, next_attempt_at, created_at, updated_at
            ) VALUES (
                $1, $2, $3, 'claim.dossier.submit',
                $4, $5, $6::jsonb, $7::jsonb, 'pending',
                0, $8, $9, $9, $9
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            outbox_uuid,
            organisation_id or "ORG-DEFAULT",
            claim_id,
            recipient_adapter,
            idempotency_key,
            payload_str,
            trace_ctx_str,
            safe_max_attempts,
            now,
        )
        if row is not None:
            return _outbox_row_to_dict(row), True

        after_race = await conn.fetchrow(
            "SELECT * FROM outbox_events WHERE idempotency_key = $1",
            idempotency_key,
        )
        assert after_race is not None
        return _outbox_row_to_dict(after_race), False


async def get_outbox_event_by_id(outbox_id: str) -> Optional[Dict[str, Any]]:
    oid = UUID(str(outbox_id))
    async with get_db_tx() as conn:
        row = await conn.fetchrow("SELECT * FROM outbox_events WHERE outbox_id = $1", oid)
        return _outbox_row_to_dict(row) if row else None


async def claim_next_outbox_event(
    worker_id: str,
    lease_seconds: int = 60,
    specific_outbox_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Claim one ready outbox event (or expired lease) using `FOR UPDATE SKIP LOCKED`."""
    now = datetime.now(timezone.utc)
    lease_until = now + timedelta(seconds=max(5, int(lease_seconds)))

    async with get_db_tx() as conn:
        if specific_outbox_id:
            oid = UUID(str(specific_outbox_id))
            row = await conn.fetchrow(
                """
                SELECT * FROM outbox_events
                WHERE outbox_id = $1
                  AND status IN ('pending', 'failed_retryable')
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """,
                oid,
            )
        else:
            row = await conn.fetchrow(
                """
                SELECT * FROM outbox_events
                WHERE (
                    status IN ('pending', 'failed_retryable') AND next_attempt_at <= $1
                ) OR (
                    status = 'processing' AND lease_expires_at IS NOT NULL AND lease_expires_at < $1
                )
                ORDER BY next_attempt_at ASC, created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """,
                now,
            )
        if not row:
            return None

        updated = await conn.fetchrow(
            """
            UPDATE outbox_events
            SET status = 'processing',
                attempts = attempts + 1,
                locked_by = $2,
                lease_expires_at = $3,
                updated_at = $1
            WHERE outbox_id = $4
            RETURNING *
            """,
            now,
            worker_id,
            lease_until,
            row["outbox_id"],
        )
        assert updated is not None
        return _outbox_row_to_dict(updated)


class OutboxDispatcher:
    """Dispatches transactional outbox events through versioned InsurerAdapter contracts."""

    def __init__(
        self,
        worker_id: str = "outbox-dispatcher-1",
        lease_seconds: int = 60,
        base_backoff_seconds: float = 2.0,
    ) -> None:
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.base_backoff_seconds = base_backoff_seconds

    async def process_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        outbox_id = UUID(event["outbox_id"])
        claim_id = event["aggregate_id"]
        org_id = event["organisation_id"]
        adapter_id = event["recipient_adapter"]
        idem_key = event["idempotency_key"]
        attempts = int(event["attempts"])
        max_attempts = int(event["max_attempts"])
        started = time.perf_counter()
        tracer = get_tracer("claimsathi.outbox")
        parent_ctx = extract_trace_context(event.get("trace_context"))

        with tracer.start_as_current_span(
            "outbox.dispatch_insurer_submission",
            context=parent_ctx,
            attributes={
                "claimsathi.claim_id": claim_id,
                "claimsathi.outbox_id": str(outbox_id),
                "claimsathi.organisation_id": org_id,
                "claimsathi.insurer_adapter": adapter_id,
            },
        ):
            try:
                adapter = get_adapter(adapter_id)
                ack = await adapter.submit_dossier(event["payload"], idem_key)
                observe_stage_latency("outbox_dispatch", time.perf_counter() - started, status="ok")
            except Exception as exc:
                observe_stage_latency("outbox_dispatch", time.perf_counter() - started, status="error")
                record_provider_failure("outbox_dispatch", adapter_id, type(exc).__name__)
                err_msg = f"{type(exc).__name__}: {exc}"
                now = datetime.now(timezone.utc)
                exhausted = attempts >= max_attempts
                new_status = "dead_letter" if exhausted else "failed_retryable"
                jitter = random.uniform(0.0, 0.25 * self.base_backoff_seconds)
                delay_sec = (2 ** max(0, attempts - 1)) * self.base_backoff_seconds + jitter
                next_run = now if exhausted else now + timedelta(seconds=delay_sec)

                async with get_db_tx() as conn:
                    updated = await conn.fetchrow(
                        """
                        UPDATE outbox_events
                        SET status = $2,
                            last_error = $3,
                            next_attempt_at = $4,
                            locked_by = NULL,
                            lease_expires_at = NULL,
                            updated_at = $1
                        WHERE outbox_id = $5
                        RETURNING *
                        """,
                        now,
                        new_status,
                        err_msg[:1000],
                        next_run,
                        outbox_id,
                    )
                    if exhausted:
                        cur_status_raw = await conn.fetchval("SELECT status FROM claims WHERE id = $1", claim_id)
                        if cur_status_raw:
                            cur_norm = normalize_claim_status(cur_status_raw)
                            if cur_norm == ClaimStatus.QUEUED_FOR_SUBMISSION.value:
                                await transition_claim_status(
                                    conn,
                                    claim_id,
                                    ClaimStatus.REQUIRES_ACTION,
                                    actor_id=self.worker_id,
                                    actor_role="system",
                                    reason=f"Outbox dead-letter after {attempts} attempt(s): {err_msg[:240]}",
                                    extra_updates={"insurer_submission_status": "delivery_failed"},
                                    title=f"Insurer Delivery Requires Action ({adapter_id})",
                                )
                    assert updated is not None
                    return _outbox_row_to_dict(updated)

            now = datetime.now(timezone.utc)
            now_iso = now.isoformat()
            async with get_db_tx() as conn:
                await conn.execute(
                    """
                    INSERT INTO insurer_submissions (
                        submission_id, claim_id, organisation_id, recipient, recipient_display_name,
                        adapter_payload_json, delivery_status, insurer_claim_reference,
                        processing_status, pipeline_steps_json, submitted_at
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                    ON CONFLICT (submission_id) DO UPDATE SET
                        claim_id = EXCLUDED.claim_id,
                        organisation_id = EXCLUDED.organisation_id,
                        recipient = EXCLUDED.recipient,
                        recipient_display_name = EXCLUDED.recipient_display_name,
                        adapter_payload_json = EXCLUDED.adapter_payload_json,
                        delivery_status = EXCLUDED.delivery_status,
                        insurer_claim_reference = EXCLUDED.insurer_claim_reference,
                        processing_status = EXCLUDED.processing_status,
                        pipeline_steps_json = EXCLUDED.pipeline_steps_json,
                        submitted_at = EXCLUDED.submitted_at
                    """,
                    ack.submission_id,
                    claim_id,
                    org_id,
                    ack.recipient,
                    ack.recipient_display_name,
                    json.dumps(ack.mapped_payload),
                    ack.delivery_status,
                    ack.insurer_claim_reference,
                    ack.processing_status,
                    json.dumps(ack.pipeline_steps),
                    now_iso,
                )

                cur_status_raw = await conn.fetchval("SELECT status FROM claims WHERE id = $1", claim_id)
                if cur_status_raw:
                    cur_norm = normalize_claim_status(cur_status_raw)
                    if cur_norm == ClaimStatus.QUEUED_FOR_SUBMISSION.value and cur_norm not in TERMINAL_CLAIM_STATES:
                        await transition_claim_status(
                            conn,
                            claim_id,
                            ClaimStatus.SUBMITTED_TO_INSURER,
                            actor_id=self.worker_id,
                            actor_role="system",
                            reason=(
                                f"Submitted to {adapter_id} via outbox {outbox_id} "
                                f"(ref={ack.insurer_claim_reference}, submission={ack.submission_id})"
                            ),
                            extra_updates={"insurer_submission_status": "simulated_submitted"},
                            title=f"Submitted to Insurer ({ack.submission_id})",
                        )

                updated = await conn.fetchrow(
                    """
                    UPDATE outbox_events
                    SET status = 'dispatched',
                        submission_id = $2,
                        external_reference = $3,
                        locked_by = NULL,
                        lease_expires_at = NULL,
                        last_error = NULL,
                        updated_at = $1
                    WHERE outbox_id = $4
                    RETURNING *
                    """,
                    now,
                    ack.submission_id,
                    ack.insurer_claim_reference,
                    outbox_id,
                )
                assert updated is not None
                return _outbox_row_to_dict(updated)

    async def process_next(self) -> Optional[Dict[str, Any]]:
        claimed = await claim_next_outbox_event(
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if not claimed:
            return None
        return await self.process_event(claimed)

    async def dispatch_event_by_id(self, outbox_id: str) -> Optional[Dict[str, Any]]:
        claimed = await claim_next_outbox_event(
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
            specific_outbox_id=outbox_id,
        )
        if not claimed:
            return await get_outbox_event_by_id(outbox_id)
        return await self.process_event(claimed)


async def _amain(args: argparse.Namespace) -> None:
    await open_db_pool()
    await init_db()
    dispatcher = OutboxDispatcher(worker_id=args.worker_id, lease_seconds=args.lease_seconds)
    try:
        if args.once:
            res = await dispatcher.process_next()
            logger.info("Outbox --once result: %s", res["status"] if res else "idle")
            return
        while True:
            processed = await dispatcher.process_next()
            if not processed:
                await asyncio.sleep(args.poll_interval)
    finally:
        await close_db_pool()


def main() -> None:
    parser = argparse.ArgumentParser(description="ClaimSathi AI Transactional Outbox Dispatcher")
    parser.add_argument("--once", action="store_true", help="Dispatch at most one ready outbox event and exit.")
    parser.add_argument("--worker-id", default=f"outbox-{uuid4().hex[:8]}")
    parser.add_argument("--lease-seconds", type=int, default=60)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    asyncio.run(_amain(parser.parse_args()))


if __name__ == "__main__":
    main()
