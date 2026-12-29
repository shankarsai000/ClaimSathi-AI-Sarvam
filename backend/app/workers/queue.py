"""Transactional PostgreSQL Job Queue (`evidence_jobs` & `evidence_upload_intents`) [S2.3][G-06].

Guarantees:
1. Upload confirmation and job enqueue happen inside ONE PostgreSQL transaction (`enqueue_evidence_job_atomic`).
2. Workers claim ready/expired jobs with `SELECT ... FOR UPDATE SKIP LOCKED` + lease expiration.
3. Exponential backoff with jitter (`(2 ** attempts) * base_backoff_seconds`) and dead-letter queue transition.
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from uuid import uuid4

import asyncpg

from ..auth import DEFAULT_ORG_ID
from ..database import get_db_conn, get_db_tx
from ..observability.tracing import inject_trace_context


def _intent_row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
    return {
        "evidence_id": row["evidence_id"],
        "organisation_id": row["organisation_id"],
        "claim_id": row["claim_id"],
        "created_by_user_id": row["created_by_user_id"],
        "storage_bucket": row["storage_bucket"],
        "storage_key": row["storage_key"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "max_bytes": int(row["max_bytes"]),
        "status": row["status"],
        "expires_at": row["expires_at"].isoformat() if row["expires_at"] else None,
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "confirmed_at": row["confirmed_at"].isoformat() if row["confirmed_at"] else None,
    }


def _job_row_to_dict(row: asyncpg.Record) -> Dict[str, Any]:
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
        "job_id": str(row["job_id"]),
        "organisation_id": row["organisation_id"],
        "claim_id": row["claim_id"],
        "evidence_id": row["evidence_id"],
        "created_by_user_id": row["created_by_user_id"],
        "idempotency_key": row["idempotency_key"],
        "status": row["status"],
        "current_stage": row["current_stage"],
        "attempts": int(row["attempts"]),
        "max_attempts": int(row["max_attempts"]),
        "run_after": row["run_after"].isoformat() if row["run_after"] else None,
        "locked_by": row["locked_by"],
        "lease_expires_at": row["lease_expires_at"].isoformat() if row["lease_expires_at"] else None,
        "last_error": row["last_error"],
        "payload": payload,
        "trace_context": trace_ctx,
        "result_verification_id": row["result_verification_id"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


async def create_upload_intent_record(
    *,
    evidence_id: str,
    organisation_id: str,
    claim_id: Optional[str],
    created_by_user_id: str,
    storage_bucket: str,
    storage_key: str,
    filename: str,
    content_type: str,
    max_bytes: int,
    ttl_seconds: int = 300,
) -> Dict[str, Any]:
    """Persist a tracked presigned S3 upload intent before client PUT."""
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=max(1, int(ttl_seconds)))
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO evidence_upload_intents (
                evidence_id, organisation_id, claim_id, created_by_user_id,
                storage_bucket, storage_key, filename, content_type, max_bytes,
                status, expires_at, created_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'pending', $10, $11)
            RETURNING *
            """,
            evidence_id,
            organisation_id or DEFAULT_ORG_ID,
            claim_id,
            created_by_user_id,
            storage_bucket,
            storage_key,
            filename,
            content_type,
            int(max_bytes),
            expires_at,
            now,
        )
        assert row is not None
        return _intent_row_to_dict(row)


async def get_upload_intent_record(evidence_id: str) -> Optional[Dict[str, Any]]:
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM evidence_upload_intents WHERE evidence_id = $1",
            evidence_id,
        )
        return _intent_row_to_dict(row) if row else None


async def enqueue_evidence_job_atomic(
    *,
    organisation_id: str,
    claim_id: Optional[str],
    evidence_id: str,
    created_by_user_id: str,
    idempotency_key: str,
    payload: Dict[str, Any],
    max_attempts: int = 4,
    storage_bucket: Optional[str] = None,
    storage_key: Optional[str] = None,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    file_size_bytes: Optional[int] = None,
    server_sha256: Optional[str] = None,
    trace_context: Optional[Dict[str, str]] = None,
) -> tuple[Dict[str, Any], bool]:
    """
    Atomically confirm upload intent + insert `evidence_jobs` (and `evidence_assets` if claim-bound)
    inside ONE PostgreSQL transaction. Returns `(job_dict, created_now)`.
    """
    org_id = organisation_id or DEFAULT_ORG_ID
    job_uuid = uuid4()
    now = datetime.now(timezone.utc)
    payload_str = json.dumps(payload or {}, sort_keys=True)
    effective_trace_ctx = trace_context if trace_context is not None else inject_trace_context()
    trace_ctx_str = json.dumps(effective_trace_ctx or {}, sort_keys=True)
    safe_max_attempts = max(1, int(max_attempts))

    if not (claim_id and storage_bucket and storage_key):
        async with get_db_conn() as conn:
            row = await conn.fetchrow(
                """
                WITH existing AS (
                    SELECT * FROM evidence_jobs WHERE idempotency_key = $1
                ),
                updated_intent AS (
                    UPDATE evidence_upload_intents
                    SET status = 'confirmed', confirmed_at = COALESCE(confirmed_at, $2)
                    WHERE evidence_id = $3
                      AND NOT EXISTS (SELECT 1 FROM existing)
                    RETURNING evidence_id
                ),
                inserted AS (
                    INSERT INTO evidence_jobs (
                        job_id, organisation_id, claim_id, evidence_id, created_by_user_id,
                        idempotency_key, status, current_stage, attempts, max_attempts,
                        run_after, payload_json, trace_context, created_at, updated_at
                    )
                    SELECT $4, $5, $6, $3, $7, $1, 'queued', 'queued', 0, $8, $2, $9::jsonb, $10::jsonb, $2, $2
                    WHERE NOT EXISTS (SELECT 1 FROM existing)
                    ON CONFLICT (idempotency_key) DO NOTHING
                    RETURNING *
                )
                SELECT *, TRUE AS _created_now FROM inserted
                UNION ALL
                SELECT *, FALSE AS _created_now FROM existing
                LIMIT 1
                """,
                idempotency_key,
                now,
                evidence_id,
                job_uuid,
                org_id,
                claim_id,
                created_by_user_id,
                safe_max_attempts,
                payload_str,
                trace_ctx_str,
            )
            if row is not None:
                return _job_row_to_dict(row), bool(row["_created_now"])

            existing_after_race = await conn.fetchrow(
                "SELECT * FROM evidence_jobs WHERE idempotency_key = $1",
                idempotency_key,
            )
            assert existing_after_race is not None
            return _job_row_to_dict(existing_after_race), False

    async with get_db_tx() as conn:
        existing = await conn.fetchrow(
            "SELECT * FROM evidence_jobs WHERE idempotency_key = $1",
            idempotency_key,
        )
        if existing:
            return _job_row_to_dict(existing), False

        await conn.execute(
            """
            UPDATE evidence_upload_intents
            SET status = 'confirmed', confirmed_at = COALESCE(confirmed_at, $2)
            WHERE evidence_id = $1
            """,
            evidence_id,
            now,
        )

        if claim_id and storage_bucket and storage_key:
            claim_exists = await conn.fetchval("SELECT id FROM claims WHERE id = $1", claim_id)
            if claim_exists:
                await conn.execute(
                    """
                    INSERT INTO evidence_assets (
                        evidence_id, claim_id, user_id, organisation_id, label,
                        media_type, capture_method, original_filename, detected_mime,
                        file_size_bytes, storage_path, storage_bucket, storage_key,
                        server_sha256, exif_metadata_json, upload_timestamp
                    ) VALUES (
                        $1, $2, $3, $4, 'Pending Worker',
                        'image', 'presigned_async', $5, $6,
                        $7, $8, $9, $10,
                        $11, '{}', $12
                    )
                    ON CONFLICT (evidence_id) DO NOTHING
                    """,
                    evidence_id,
                    claim_id,
                    created_by_user_id,
                    org_id,
                    filename or "evidence.bin",
                    content_type or "application/octet-stream",
                    int(file_size_bytes or 0),
                    f"s3://{storage_bucket}/{storage_key}",
                    storage_bucket,
                    storage_key,
                    server_sha256,
                    now.isoformat(),
                )

        row = await conn.fetchrow(
            """
            INSERT INTO evidence_jobs (
                job_id, organisation_id, claim_id, evidence_id, created_by_user_id,
                idempotency_key, status, current_stage, attempts, max_attempts,
                run_after, payload_json, trace_context, created_at, updated_at
            ) VALUES (
                $1, $2, $3, $4, $5,
                $6, 'queued', 'queued', 0, $7,
                $8, $9::jsonb, $10::jsonb, $8, $8
            )
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING *
            """,
            job_uuid,
            org_id,
            claim_id,
            evidence_id,
            created_by_user_id,
            idempotency_key,
            int(max_attempts),
            now,
            payload_str,
            trace_ctx_str,
        )
        if row is not None:
            return _job_row_to_dict(row), True

        existing_after_race = await conn.fetchrow(
            "SELECT * FROM evidence_jobs WHERE idempotency_key = $1",
            idempotency_key,
        )
        assert existing_after_race is not None
        return _job_row_to_dict(existing_after_race), False


async def claim_next_job(
    worker_id: str,
    lease_seconds: int = 60,
) -> Optional[Dict[str, Any]]:
    """Claim one ready or lease-expired job atomically using FOR UPDATE SKIP LOCKED."""
    async with get_db_tx() as conn:
        row = await conn.fetchrow(
            """
            WITH candidate AS (
                SELECT job_id
                FROM evidence_jobs
                WHERE (status IN ('queued', 'failed_retryable') AND run_after <= NOW())
                   OR (status = 'processing' AND lease_expires_at < NOW())
                ORDER BY created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE evidence_jobs j
            SET status = 'processing',
                current_stage = 'stage1_integrity',
                attempts = j.attempts + 1,
                locked_by = $1,
                lease_expires_at = NOW() + make_interval(secs => $2),
                updated_at = NOW()
            FROM candidate c
            WHERE j.job_id = c.job_id
            RETURNING j.*
            """,
            worker_id,
            float(lease_seconds),
        )
        return _job_row_to_dict(row) if row else None


async def heartbeat_job(
    job_id: str,
    worker_id: str,
    *,
    lease_seconds: int = 60,
    current_stage: Optional[str] = None,
) -> bool:
    """Extend active worker lease and optionally update current pipeline stage."""
    async with get_db_tx() as conn:
        if current_stage:
            updated = await conn.fetchval(
                """
                UPDATE evidence_jobs
                SET lease_expires_at = NOW() + make_interval(secs => $3),
                    current_stage = $4,
                    updated_at = NOW()
                WHERE job_id = $1::uuid AND locked_by = $2 AND status = 'processing'
                RETURNING job_id
                """,
                job_id,
                worker_id,
                float(lease_seconds),
                current_stage,
            )
        else:
            updated = await conn.fetchval(
                """
                UPDATE evidence_jobs
                SET lease_expires_at = NOW() + make_interval(secs => $3),
                    updated_at = NOW()
                WHERE job_id = $1::uuid AND locked_by = $2 AND status = 'processing'
                RETURNING job_id
                """,
                job_id,
                worker_id,
                float(lease_seconds),
            )
        return updated is not None


async def mark_job_succeeded(
    job_id: str,
    worker_id: str,
    verification_id: str,
) -> bool:
    """Transition job to `succeeded` cleanly once final verdict is persisted."""
    async with get_db_tx() as conn:
        updated = await conn.fetchval(
            """
            UPDATE evidence_jobs
            SET status = 'succeeded',
                current_stage = 'completed',
                result_verification_id = $3,
                last_error = NULL,
                lease_expires_at = NULL,
                updated_at = NOW()
            WHERE job_id = $1::uuid AND locked_by = $2 AND status = 'processing'
            RETURNING job_id
            """,
            job_id,
            worker_id,
            verification_id,
        )
        return updated is not None


async def mark_job_failed(
    job_id: str,
    worker_id: str,
    error_message: str,
    *,
    base_backoff_seconds: float = 5.0,
    jitter_seconds: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Record job failure with exponential backoff `(2 ** attempts) * base_backoff_seconds + jitter`,
    or route to `dead_letter` once `attempts >= max_attempts`.
    """
    truncated_err = (error_message or "Unknown worker error")[:1000]
    async with get_db_tx() as conn:
        current = await conn.fetchrow(
            "SELECT attempts, max_attempts FROM evidence_jobs WHERE job_id = $1::uuid",
            job_id,
        )
        if not current:
            return None
        attempts = int(current["attempts"])
        max_attempts = int(current["max_attempts"])
        if attempts >= max_attempts:
            row = await conn.fetchrow(
                """
                UPDATE evidence_jobs
                SET status = 'dead_letter',
                    current_stage = 'dead_letter',
                    last_error = $3,
                    locked_by = NULL,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE job_id = $1::uuid AND (locked_by = $2 OR locked_by IS NULL)
                RETURNING *
                """,
                job_id,
                worker_id,
                truncated_err,
            )
            return _job_row_to_dict(row) if row else None

        jitter = (
            float(jitter_seconds)
            if jitter_seconds is not None
            else random.uniform(0.0, min(2.0, float(base_backoff_seconds) * 0.25))
        )
        delay_seconds = (2 ** max(0, attempts - 1)) * float(base_backoff_seconds) + jitter
        row = await conn.fetchrow(
            """
            UPDATE evidence_jobs
            SET status = 'failed_retryable',
                current_stage = 'retry_scheduled',
                run_after = NOW() + make_interval(secs => $4),
                last_error = $3,
                locked_by = NULL,
                lease_expires_at = NULL,
                updated_at = NOW()
            WHERE job_id = $1::uuid AND (locked_by = $2 OR locked_by IS NULL)
            RETURNING *
            """,
            job_id,
            worker_id,
            truncated_err,
            float(delay_seconds),
        )
        return _job_row_to_dict(row) if row else None


async def get_job_by_id(job_id: str) -> Optional[Dict[str, Any]]:
    async with get_db_conn() as conn:
        try:
            row = await conn.fetchrow(
                "SELECT * FROM evidence_jobs WHERE job_id = $1::uuid",
                job_id,
            )
        except Exception:
            return None
        return _job_row_to_dict(row) if row else None


async def get_job_by_idempotency_key(idempotency_key: str) -> Optional[Dict[str, Any]]:
    """Fetch an evidence job record by its unique idempotency key."""
    key = (idempotency_key or "").strip()
    if not key:
        return None
    async with get_db_conn() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM evidence_jobs WHERE idempotency_key = $1",
            key,
        )
        return _job_row_to_dict(row) if row else None


async def list_dead_letter_jobs(
    org_id: Optional[str] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    async with get_db_tx() as conn:
        if org_id:
            rows = await conn.fetch(
                """
                SELECT * FROM evidence_jobs
                WHERE status = 'dead_letter' AND organisation_id = $1
                ORDER BY updated_at DESC
                LIMIT $2
                """,
                org_id,
                int(limit),
            )
        else:
            rows = await conn.fetch(
                """
                SELECT * FROM evidence_jobs
                WHERE status = 'dead_letter'
                ORDER BY updated_at DESC
                LIMIT $1
                """,
                int(limit),
            )
        return [_job_row_to_dict(r) for r in rows]
