"""Explicit Finite State Machine for Claim Lifecycle Transitions [S2.5][G-09].

Enforces:
1. Canonical 14-state lifecycle matching PostgreSQL `claim_states` lookup & FK.
2. Explicit `(from_state, to_state) -> TransitionRule(allowed_roles, requires_reason)`.
3. Strict human-only safeguard: `closed_declined_human` is ONLY reachable by
   `adjuster` or `org_admin` with a mandatory non-empty reason (never system or webhook).
4. Optimistic locking (`UPDATE claims SET status = $1 ... WHERE id = $2 AND status = $3`)
   paired with atomic `claim_status_events` + `audit_logs` insertion in the SAME transaction.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, FrozenSet, Mapping, Optional, Tuple
from uuid import uuid4

import asyncpg

from ..models import ClaimStatus

CANONICAL_CLAIM_STATES: FrozenSet[str] = frozenset(
    {
        ClaimStatus.DRAFT.value,
        ClaimStatus.INTAKE_IN_PROGRESS.value,
        ClaimStatus.INTAKE_CONFIRMED.value,
        ClaimStatus.EVIDENCE_PENDING.value,
        ClaimStatus.VERIFICATION_IN_PROGRESS.value,
        ClaimStatus.DOSSIER_READY.value,
        ClaimStatus.QUEUED_FOR_SUBMISSION.value,
        ClaimStatus.SUBMITTED_TO_INSURER.value,
        ClaimStatus.ACKNOWLEDGED_BY_INSURER.value,
        ClaimStatus.UNDER_SURVEYOR_REVIEW.value,
        ClaimStatus.APPROVED_FOR_SETTLEMENT.value,
        ClaimStatus.REQUIRES_ACTION.value,
        ClaimStatus.CLOSED_DECLINED_HUMAN.value,
        ClaimStatus.WITHDRAWN.value,
    }
)

TERMINAL_CLAIM_STATES: FrozenSet[str] = frozenset(
    {
        ClaimStatus.APPROVED_FOR_SETTLEMENT.value,
        ClaimStatus.CLOSED_DECLINED_HUMAN.value,
        ClaimStatus.WITHDRAWN.value,
    }
)

LEGACY_STATUS_MAP: Mapping[str, str] = {
    "pending_info": ClaimStatus.INTAKE_IN_PROGRESS.value,
    "confirmed": ClaimStatus.INTAKE_CONFIRMED.value,
    "screened": ClaimStatus.VERIFICATION_IN_PROGRESS.value,
    "report_generated": ClaimStatus.DOSSIER_READY.value,
    "submitted": ClaimStatus.SUBMITTED_TO_INSURER.value,
    "archived": ClaimStatus.WITHDRAWN.value,
}

# Roles permitted to drive transitions inside state_machine (note: `auditor_readonly` is NEVER permitted)
_CLAIMANT_AND_OPS = frozenset({"claimant", "adjuster", "org_admin"})
_ALL_PROCESS_ACTORS = frozenset({"claimant", "adjuster", "reviewer", "surveyor", "org_admin", "system"})
_OPS_AND_SYSTEM = frozenset({"adjuster", "reviewer", "surveyor", "org_admin", "system"})
_HUMAN_DECLINE_ONLY = frozenset({"adjuster", "org_admin"})
_SUBMISSION_ACTORS = frozenset({"claimant", "adjuster", "reviewer", "surveyor", "org_admin", "platform_admin"})
_OUTBOX_DISPATCH_ACTORS = frozenset({"system", "adjuster", "org_admin", "platform_admin"})
_INSURER_CALLBACK_ACTORS = frozenset({"insurer_webhook", "adjuster", "org_admin"})


def normalize_claim_status(value: str | ClaimStatus) -> str:
    """Normalize canonical or legacy claim status strings into canonical state names."""
    raw = value.value if isinstance(value, ClaimStatus) else str(value or "").strip().lower()
    mapped = LEGACY_STATUS_MAP.get(raw, raw)
    if mapped not in CANONICAL_CLAIM_STATES:
        raise InvalidStateTransitionError(f"Unknown claim status '{value}'.")
    return mapped


@dataclass(frozen=True)
class TransitionRule:
    allowed_roles: FrozenSet[str]
    requires_reason: bool = False


class ClaimStateMachineError(Exception):
    """Base error for claim state machine violations."""


class ClaimNotFoundError(ClaimStateMachineError):
    """Raised when the target claim does not exist."""


class InvalidStateTransitionError(ClaimStateMachineError):
    """Raised when an edge `(from_state, to_state)` is illegal or reason is missing."""


class UnauthorizedStateTransitionError(ClaimStateMachineError):
    """Raised when the caller's role is not permitted for a valid transition."""


class OptimisticLockError(ClaimStateMachineError):
    """Raised on concurrent status modification conflict."""


ALLOWED_TRANSITIONS: Mapping[Tuple[str, str], TransitionRule] = {
    # draft
    ("draft", "intake_in_progress"): TransitionRule(frozenset({"claimant", "adjuster", "org_admin", "system"})),
    ("draft", "intake_confirmed"): TransitionRule(_CLAIMANT_AND_OPS),
    ("draft", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # intake_in_progress
    ("intake_in_progress", "intake_confirmed"): TransitionRule(_CLAIMANT_AND_OPS),
    ("intake_in_progress", "evidence_pending"): TransitionRule(frozenset({"claimant", "adjuster", "org_admin", "system"})),
    ("intake_in_progress", "requires_action"): TransitionRule(_OPS_AND_SYSTEM, requires_reason=True),
    ("intake_in_progress", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # intake_confirmed
    ("intake_confirmed", "intake_in_progress"): TransitionRule(_CLAIMANT_AND_OPS),
    ("intake_confirmed", "evidence_pending"): TransitionRule(frozenset({"claimant", "adjuster", "org_admin", "system"})),
    ("intake_confirmed", "verification_in_progress"): TransitionRule(_ALL_PROCESS_ACTORS),
    ("intake_confirmed", "dossier_ready"): TransitionRule(_ALL_PROCESS_ACTORS),
    ("intake_confirmed", "requires_action"): TransitionRule(_OPS_AND_SYSTEM, requires_reason=True),
    ("intake_confirmed", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    ("intake_confirmed", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # evidence_pending
    ("evidence_pending", "verification_in_progress"): TransitionRule(_ALL_PROCESS_ACTORS),
    ("evidence_pending", "dossier_ready"): TransitionRule(_OPS_AND_SYSTEM),
    ("evidence_pending", "requires_action"): TransitionRule(_OPS_AND_SYSTEM, requires_reason=True),
    ("evidence_pending", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    ("evidence_pending", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # verification_in_progress
    ("verification_in_progress", "dossier_ready"): TransitionRule(_OPS_AND_SYSTEM),
    ("verification_in_progress", "evidence_pending"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    ("verification_in_progress", "requires_action"): TransitionRule(_OPS_AND_SYSTEM, requires_reason=True),
    ("verification_in_progress", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    ("verification_in_progress", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # dossier_ready
    ("dossier_ready", "evidence_pending"): TransitionRule(_CLAIMANT_AND_OPS),
    ("dossier_ready", "queued_for_submission"): TransitionRule(_SUBMISSION_ACTORS),
    ("dossier_ready", "requires_action"): TransitionRule(_OPS_AND_SYSTEM, requires_reason=True),
    ("dossier_ready", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    ("dossier_ready", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # queued_for_submission
    ("queued_for_submission", "submitted_to_insurer"): TransitionRule(_OUTBOX_DISPATCH_ACTORS),
    ("queued_for_submission", "requires_action"): TransitionRule(
        frozenset({"system", "adjuster", "org_admin", "insurer_webhook"}), requires_reason=True
    ),
    ("queued_for_submission", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
    # submitted_to_insurer
    ("submitted_to_insurer", "acknowledged_by_insurer"): TransitionRule(_INSURER_CALLBACK_ACTORS),
    ("submitted_to_insurer", "under_surveyor_review"): TransitionRule(
        frozenset({"insurer_webhook", "surveyor", "adjuster", "org_admin"})
    ),
    ("submitted_to_insurer", "approved_for_settlement"): TransitionRule(_INSURER_CALLBACK_ACTORS),
    ("submitted_to_insurer", "requires_action"): TransitionRule(
        frozenset({"insurer_webhook", "surveyor", "adjuster", "org_admin"}), requires_reason=True
    ),
    ("submitted_to_insurer", "queued_for_submission"): TransitionRule(_SUBMISSION_ACTORS),
    ("submitted_to_insurer", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    # acknowledged_by_insurer
    ("acknowledged_by_insurer", "under_surveyor_review"): TransitionRule(
        frozenset({"insurer_webhook", "surveyor", "adjuster", "org_admin"})
    ),
    ("acknowledged_by_insurer", "approved_for_settlement"): TransitionRule(_INSURER_CALLBACK_ACTORS),
    ("acknowledged_by_insurer", "requires_action"): TransitionRule(
        frozenset({"insurer_webhook", "surveyor", "adjuster", "org_admin"}), requires_reason=True
    ),
    ("acknowledged_by_insurer", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    # under_surveyor_review
    ("under_surveyor_review", "approved_for_settlement"): TransitionRule(_INSURER_CALLBACK_ACTORS),
    ("under_surveyor_review", "requires_action"): TransitionRule(
        frozenset({"insurer_webhook", "surveyor", "adjuster", "org_admin"}), requires_reason=True
    ),
    ("under_surveyor_review", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    # requires_action
    ("requires_action", "intake_in_progress"): TransitionRule(_CLAIMANT_AND_OPS),
    ("requires_action", "evidence_pending"): TransitionRule(_CLAIMANT_AND_OPS),
    ("requires_action", "verification_in_progress"): TransitionRule(_OPS_AND_SYSTEM),
    ("requires_action", "dossier_ready"): TransitionRule(_OPS_AND_SYSTEM),
    ("requires_action", "queued_for_submission"): TransitionRule(_SUBMISSION_ACTORS),
    ("requires_action", "acknowledged_by_insurer"): TransitionRule(_INSURER_CALLBACK_ACTORS),
    ("requires_action", "under_surveyor_review"): TransitionRule(
        frozenset({"insurer_webhook", "surveyor", "adjuster", "org_admin"})
    ),
    ("requires_action", "approved_for_settlement"): TransitionRule(_INSURER_CALLBACK_ACTORS),
    ("requires_action", "closed_declined_human"): TransitionRule(_HUMAN_DECLINE_ONLY, requires_reason=True),
    ("requires_action", "withdrawn"): TransitionRule(_CLAIMANT_AND_OPS, requires_reason=True),
}


def validate_transition(
    from_state: str | ClaimStatus,
    to_state: str | ClaimStatus,
    actor_role: str,
    reason: str = "",
) -> TransitionRule:
    """Validate transition graph edge, actor role authorization, and mandatory reason."""
    src = normalize_claim_status(from_state)
    dst = normalize_claim_status(to_state)

    if src in TERMINAL_CLAIM_STATES:
        raise InvalidStateTransitionError(
            f"Claim is in terminal state '{src}' and cannot transition to '{dst}'."
        )
    if src == dst:
        raise InvalidStateTransitionError(f"Claim is already in state '{src}'.")

    rule = ALLOWED_TRANSITIONS.get((src, dst))
    if rule is None:
        raise InvalidStateTransitionError(
            f"Illegal claim state transition '{src}' -> '{dst}'."
        )

    cleaned_role = (actor_role or "").strip().lower()
    if cleaned_role not in rule.allowed_roles:
        raise UnauthorizedStateTransitionError(
            f"Role '{cleaned_role}' is not authorized for transition '{src}' -> '{dst}'."
        )

    cleaned_reason = (reason or "").strip()
    if rule.requires_reason and not cleaned_reason:
        raise InvalidStateTransitionError(
            f"Transition '{src}' -> '{dst}' requires a non-empty reason."
        )

    return rule


async def transition_claim_status(
    tx: asyncpg.Connection,
    claim_id: str,
    target_state: str | ClaimStatus,
    actor_id: str,
    actor_role: str,
    reason: str = "",
    expected_current_state: Optional[str | ClaimStatus] = None,
    *,
    extra_updates: Optional[Dict[str, str]] = None,
    title: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Single transactional entrypoint for ALL `claims.status` mutations.

    Performs:
    1. Row lock / state read (`FOR UPDATE`) and optional expected_current_state check.
    2. State machine + role + reason validation (`validate_transition`).
    3. Optimistic-lock atomic `UPDATE claims SET status = $1, updated_at = $2 ... WHERE id = $N AND status = $(N+1)`.
    4. `claim_status_events` + `audit_logs` insertion in the SAME PostgreSQL transaction `tx`.
    """
    row = await tx.fetchrow(
        "SELECT id, organisation_id, status FROM claims WHERE id = $1 FOR UPDATE",
        claim_id,
    )
    if not row:
        raise ClaimNotFoundError(f"Claim '{claim_id}' not found.")

    current_state = normalize_claim_status(row["status"])
    org_id = row["organisation_id"] or "ORG-DEFAULT"

    if expected_current_state is not None:
        expected_norm = normalize_claim_status(expected_current_state)
        if current_state != expected_norm:
            raise OptimisticLockError(
                f"Expected claim '{claim_id}' status '{expected_norm}', found '{current_state}'."
            )

    dst = normalize_claim_status(target_state)
    cleaned_role = (actor_role or "").strip().lower()
    cleaned_reason = (reason or "").strip()
    validate_transition(current_state, dst, cleaned_role, cleaned_reason)

    now_iso = datetime.now(timezone.utc).isoformat()
    set_clauses = ["status = $1", "updated_at = $2"]
    params: list[Any] = [dst, now_iso]

    if extra_updates:
        allowed_extra = {"report_status", "insurer_submission_status"}
        for k, v in extra_updates.items():
            if k not in allowed_extra:
                raise ValueError(f"Unsupported extra update column '{k}' in state transition.")
            params.append(v)
            set_clauses.append(f"{k} = ${len(params)}")

    params.append(claim_id)
    id_param = len(params)
    params.append(current_state)
    status_param = len(params)

    updated = await tx.fetchrow(
        f"""
        UPDATE claims
        SET {', '.join(set_clauses)}
        WHERE id = ${id_param} AND status = ${status_param}
        RETURNING id, organisation_id, status, updated_at
        """,
        *params,
    )
    if not updated:
        raise OptimisticLockError(
            f"Concurrent status modification detected for claim '{claim_id}' (expected '{current_state}')."
        )

    event_title = title or f"Claim Status: {current_state} -> {dst}"
    event_desc = cleaned_reason or f"Claim transitioned from '{current_state}' to '{dst}' by {cleaned_role}."

    await tx.execute(
        """
        INSERT INTO claim_status_events (
            claim_id, organisation_id, status, from_status, actor_id, actor_role, reason, title, description, timestamp
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        """,
        claim_id,
        org_id,
        dst,
        current_state,
        actor_id,
        cleaned_role,
        cleaned_reason or None,
        event_title,
        event_desc,
        now_iso,
    )

    audit_id = f"AUD-{uuid4().hex[:10].upper()}"
    audit_details = json.dumps(
        {
            "claim_id": claim_id,
            "from_status": current_state,
            "to_status": dst,
            "actor_role": cleaned_role,
            "reason": cleaned_reason,
        },
        sort_keys=True,
    )
    await tx.execute(
        """
        INSERT INTO audit_logs (
            log_id, user_id, organisation_id, claim_id, action, details,
            ip_address, timestamp, resource_type, resource_id, outcome
        ) VALUES ($1, $2, $3, $4, 'CLAIM_STATUS_TRANSITION', $5, '127.0.0.1', $6, 'claim', $4, 'SUCCESS')
        """,
        audit_id,
        actor_id,
        org_id,
        claim_id,
        audit_details,
        now_iso,
    )

    return {
        "claim_id": claim_id,
        "organisation_id": org_id,
        "from_status": current_state,
        "to_status": dst,
        "actor_id": actor_id,
        "actor_role": cleaned_role,
        "reason": cleaned_reason,
        "updated_at": now_iso,
    }
