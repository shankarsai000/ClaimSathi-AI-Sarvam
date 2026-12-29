"""Signed Insurer Webhook Callback Endpoint [S2.6][G-09]."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..claims.state_machine import (
    TERMINAL_CLAIM_STATES,
    normalize_claim_status,
    transition_claim_status,
)
from ..config import get_settings
from ..database import get_db_tx
from ..integrations import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    UnknownInsurerAdapterError,
    WebhookReplayError,
    WebhookSignatureError,
    get_adapter,
    verify_webhook_signature,
)
from ..models import ClaimStatus

v1_callbacks_router = APIRouter(prefix="/v1/insurer-callbacks", tags=["Insurer Callbacks v1"])

_CALLBACK_EVENT_TO_STATE = {
    "acknowledged": ClaimStatus.ACKNOWLEDGED_BY_INSURER.value,
    "acknowledged_by_insurer": ClaimStatus.ACKNOWLEDGED_BY_INSURER.value,
    "under_surveyor_review": ClaimStatus.UNDER_SURVEYOR_REVIEW.value,
    "requires_action": ClaimStatus.REQUIRES_ACTION.value,
    "approved_for_settlement": ClaimStatus.APPROVED_FOR_SETTLEMENT.value,
    # Automated insurer webhooks may NEVER decline/close without human adjuster sign-off:
    "declined_recommended": ClaimStatus.REQUIRES_ACTION.value,
}

_PROGRESSION_RANK = {
    ClaimStatus.DRAFT.value: 0,
    ClaimStatus.INTAKE_IN_PROGRESS.value: 1,
    ClaimStatus.INTAKE_CONFIRMED.value: 2,
    ClaimStatus.EVIDENCE_PENDING.value: 3,
    ClaimStatus.VERIFICATION_IN_PROGRESS.value: 4,
    ClaimStatus.DOSSIER_READY.value: 5,
    ClaimStatus.QUEUED_FOR_SUBMISSION.value: 6,
    ClaimStatus.SUBMITTED_TO_INSURER.value: 7,
    ClaimStatus.ACKNOWLEDGED_BY_INSURER.value: 8,
    ClaimStatus.UNDER_SURVEYOR_REVIEW.value: 9,
    ClaimStatus.APPROVED_FOR_SETTLEMENT.value: 10,
    ClaimStatus.CLOSED_DECLINED_HUMAN.value: 11,
    ClaimStatus.WITHDRAWN.value: 11,
}


class InsurerWebhookPayload(BaseModel):
    external_event_id: str = Field(..., min_length=1, max_length=160)
    claim_id: str = Field(..., min_length=1, max_length=64)
    submission_id: Optional[str] = Field(default=None, max_length=64)
    event_status: str = Field(..., min_length=1, max_length=64)
    reason: Optional[str] = Field(default=None, max_length=500)
    insurer_claim_reference: Optional[str] = Field(default=None, max_length=120)
    metadata: Dict[str, Any] = Field(default_factory=dict)


@v1_callbacks_router.post("/{adapter_id}")
async def receive_insurer_callback(adapter_id: str, request: Request):
    """
    Receive HMAC-SHA256 signed & replay-checked webhook callbacks from an insurer adapter.
    Deduplicates `external_event_id`, ignores stale/out-of-order or post-terminal callbacks,
    and drives valid transitions exclusively through `transition_claim_status`.
    """
    try:
        adapter = get_adapter(adapter_id)
    except UnknownInsurerAdapterError:
        raise HTTPException(status_code=404, detail=f"Unknown insurer adapter '{adapter_id}'.")

    raw_body = await request.body()
    sig_hdr = request.headers.get(SIGNATURE_HEADER)
    ts_hdr = request.headers.get(TIMESTAMP_HEADER)
    settings = get_settings()

    try:
        event_epoch, payload_hash = verify_webhook_signature(
            secret=adapter.get_webhook_secret(),
            raw_body=raw_body,
            signature_header=sig_hdr,
            timestamp_header=ts_hdr,
            replay_window_seconds=settings.insurer_webhook_replay_window_seconds,
        )
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    except WebhookReplayError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    try:
        parsed_dict = json.loads(raw_body.decode("utf-8"))
        payload = InsurerWebhookPayload(**parsed_dict)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid webhook JSON payload: {exc}")

    normalized_event = payload.event_status.strip().lower()
    target_state = _CALLBACK_EVENT_TO_STATE.get(normalized_event)
    if not target_state:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported webhook event_status '{payload.event_status}'.",
        )

    event_dt = datetime.fromtimestamp(event_epoch, tz=timezone.utc)
    now_dt = datetime.now(timezone.utc)
    callback_uuid = uuid4()

    async with get_db_tx() as conn:
        dup = await conn.fetchrow(
            "SELECT callback_id, applied, rejection_reason, claim_id FROM insurer_callbacks WHERE external_event_id = $1",
            payload.external_event_id,
        )
        if dup:
            return {
                "callback_id": str(dup["callback_id"]),
                "external_event_id": payload.external_event_id,
                "status": "duplicate_ignored",
                "applied": False,
                "rejection_reason": dup["rejection_reason"] or "duplicate_external_event_id",
            }

        claim_row = await conn.fetchrow(
            "SELECT id, organisation_id, status FROM claims WHERE id = $1 FOR UPDATE",
            payload.claim_id,
        )
        if not claim_row:
            raise HTTPException(status_code=404, detail=f"Claim '{payload.claim_id}' not found.")

        org_id = claim_row["organisation_id"] or "ORG-DEFAULT"
        cur_state = normalize_claim_status(claim_row["status"])

        latest_applied_ts = await conn.fetchval(
            """
            SELECT MAX(event_timestamp) FROM insurer_callbacks
            WHERE claim_id = $1 AND applied = TRUE
            """,
            payload.claim_id,
        )

        rejection_reason: Optional[str] = None
        if cur_state in TERMINAL_CLAIM_STATES:
            rejection_reason = f"terminal_state:{cur_state}"
        elif latest_applied_ts is not None and event_dt < latest_applied_ts:
            rejection_reason = "delayed_timestamp_older_than_latest_applied"
        elif _PROGRESSION_RANK.get(cur_state, -1) < _PROGRESSION_RANK[ClaimStatus.SUBMITTED_TO_INSURER.value]:
            rejection_reason = f"claim_not_yet_submitted:{cur_state}"
        elif (
            cur_state != ClaimStatus.REQUIRES_ACTION.value
            and target_state != ClaimStatus.REQUIRES_ACTION.value
            and _PROGRESSION_RANK.get(cur_state, -1) >= _PROGRESSION_RANK.get(target_state, 0)
        ):
            rejection_reason = f"out_of_order_regression:{cur_state}->{target_state}"

        if rejection_reason:
            await conn.execute(
                """
                INSERT INTO insurer_callbacks (
                    callback_id, organisation_id, claim_id, submission_id, adapter_id,
                    external_event_id, event_status, event_timestamp, payload_hash,
                    payload_json, signature_valid, applied, rejection_reason, received_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, TRUE, FALSE, $11, $12)
                """,
                callback_uuid,
                org_id,
                payload.claim_id,
                payload.submission_id,
                adapter_id,
                payload.external_event_id,
                normalized_event,
                event_dt,
                payload_hash,
                json.dumps(parsed_dict, sort_keys=True),
                rejection_reason,
                now_dt,
            )
            return {
                "callback_id": str(callback_uuid),
                "external_event_id": payload.external_event_id,
                "status": "ignored_stale_or_terminal",
                "applied": False,
                "claim_status": cur_state,
                "rejection_reason": rejection_reason,
            }

        eff_reason = (
            payload.reason
            or f"Insurer callback '{normalized_event}' from {adapter_id} (event={payload.external_event_id})"
        )
        transition_res = await transition_claim_status(
            conn,
            payload.claim_id,
            target_state,
            actor_id=f"WEBHOOK-{adapter_id}",
            actor_role="insurer_webhook",
            reason=eff_reason,
            extra_updates={"insurer_submission_status": target_state},
            title=f"Insurer Webhook: {target_state}",
        )

        if payload.submission_id:
            await conn.execute(
                "UPDATE insurer_submissions SET processing_status = $1 WHERE submission_id = $2",
                normalized_event,
                payload.submission_id,
            )

        await conn.execute(
            """
            INSERT INTO insurer_callbacks (
                callback_id, organisation_id, claim_id, submission_id, adapter_id,
                external_event_id, event_status, event_timestamp, payload_hash,
                payload_json, signature_valid, applied, rejection_reason, received_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, TRUE, TRUE, NULL, $11)
            """,
            callback_uuid,
            org_id,
            payload.claim_id,
            payload.submission_id,
            adapter_id,
            payload.external_event_id,
            normalized_event,
            event_dt,
            payload_hash,
            json.dumps(parsed_dict, sort_keys=True),
            now_dt,
        )

        return {
            "callback_id": str(callback_uuid),
            "external_event_id": payload.external_event_id,
            "status": "applied",
            "applied": True,
            "from_status": transition_res["from_status"],
            "claim_status": transition_res["to_status"],
        }
