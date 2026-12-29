"""
ClaimSathi AI — Claim State Machine Hypothesis Property & Canonical Schema Tests [S2.5][S2.6][G-09].
"""

from __future__ import annotations

import asyncio
import pathlib
import re
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from app.claims.state_machine import (
    ALLOWED_TRANSITIONS,
    CANONICAL_CLAIM_STATES,
    TERMINAL_CLAIM_STATES,
    InvalidStateTransitionError,
    OptimisticLockError,
    UnauthorizedStateTransitionError,
    transition_claim_status,
    validate_transition,
)
from app.database import get_db_tx, init_db, insert_claim
from app.dossier_engine import generate_claim_dossier_and_report
from app.integrations import INSURER_ADAPTER_CATALOG, get_adapter
from app.models import ClaimRecord, ClaimStatus
from app.schemas import CanonicalSchemaValidationError, validate_canonical_dossier

BACKEND_APP_DIR = pathlib.Path(__file__).resolve().parents[1] / "app"

_ALL_ROLES = [
    "claimant",
    "adjuster",
    "surveyor",
    "reviewer",
    "org_admin",
    "platform_admin",
    "auditor_readonly",
    "system",
    "insurer_webhook",
]
_ALL_STATES_LIST = sorted(CANONICAL_CLAIM_STATES)


@pytest.fixture(autouse=True)
def setup_env(monkeypatch):
    monkeypatch.setenv("APP_ENV", "development")
    asyncio.run(init_db())


@hyp_settings(max_examples=80, deadline=None)
@given(
    steps=st.lists(
        st.tuples(
            st.sampled_from(_ALL_STATES_LIST),
            st.sampled_from(_ALL_ROLES),
            st.sampled_from(["", "   ", "Verified reason from operator", "Surveyor inspection complete"]),
        ),
        min_size=1,
        max_size=20,
    ),
    start_state=st.sampled_from(
        ["draft", "intake_in_progress", "intake_confirmed", "evidence_pending", "dossier_ready"]
    ),
)
def test_hypothesis_state_machine_fuzzing_invariants(start_state: str, steps):
    """
    Property test: No arbitrary sequence of `(target_state, role, reason)` steps can:
    - leave `CANONICAL_CLAIM_STATES`
    - exit a terminal state (`approved_for_settlement`, `closed_declined_human`, `withdrawn`)
    - allow `auditor_readonly` to transition a claim
    - allow any non-human role (except adjuster/org_admin with reason) to reach `closed_declined_human`.
    """
    current = start_state
    for target, role, reason in steps:
        rule = ALLOWED_TRANSITIONS.get((current, target))
        should_succeed = (
            current not in TERMINAL_CLAIM_STATES
            and current != target
            and rule is not None
            and role in rule.allowed_roles
            and (not rule.requires_reason or bool(reason.strip()))
        )
        if should_succeed:
            validated_rule = validate_transition(current, target, role, reason)
            assert validated_rule == rule
            if target == ClaimStatus.CLOSED_DECLINED_HUMAN.value:
                assert role in ("adjuster", "org_admin")
                assert bool(reason.strip())
            assert role != "auditor_readonly"
            current = target
            assert current in CANONICAL_CLAIM_STATES
        else:
            with pytest.raises((InvalidStateTransitionError, UnauthorizedStateTransitionError)):
                validate_transition(current, target, role, reason)
            # State remains unchanged after rejected transition
            assert current in CANONICAL_CLAIM_STATES

        if current in TERMINAL_CLAIM_STATES:
            for probe_target in _ALL_STATES_LIST:
                for probe_role in _ALL_ROLES:
                    with pytest.raises((InvalidStateTransitionError, UnauthorizedStateTransitionError)):
                        validate_transition(current, probe_target, probe_role, "Attempt post-terminal")


@pytest.mark.asyncio
async def test_postgres_transitions_emit_audit_and_enforce_optimistic_lock():
    """Verify transactional DB updates, `claim_status_events` + `audit_logs`, and optimistic locking."""
    claim_id = f"CS-SM-{uuid4().hex[:6].upper()}"
    now = datetime.now(timezone.utc)
    rec = ClaimRecord(
        id=claim_id,
        customer_id="USR-100001",
        organisation_id="ORG-DEFAULT",
        policy_reference="MOT-2026-KA-9001",
        incident_location="Bengaluru",
        incident_date="2026-12-01",
        vehicle_type="car",
        damage_description="Front bumper scratch",
        transcript="Car front bumper scratched in parking",
        status=ClaimStatus.INTAKE_CONFIRMED,
        created_at=now,
        updated_at=now,
    )
    await insert_claim(rec)

    # Automated worker/system must NEVER be allowed to set `closed_declined_human`
    async with get_db_tx() as conn:
        with pytest.raises(UnauthorizedStateTransitionError):
            await transition_claim_status(
                conn,
                claim_id,
                ClaimStatus.CLOSED_DECLINED_HUMAN,
                actor_id="WORKER-1",
                actor_role="system",
                reason="Automated score decline",
            )

    # Optimistic lock rejects mismatched expected_current_state
    async with get_db_tx() as conn:
        with pytest.raises(OptimisticLockError):
            await transition_claim_status(
                conn,
                claim_id,
                ClaimStatus.DOSSIER_READY,
                actor_id="USR-100001",
                actor_role="claimant",
                reason="Test lock check",
                expected_current_state=ClaimStatus.EVIDENCE_PENDING,
            )

    # Valid transition sequence emits matching status event and audit log row atomically
    async with get_db_tx() as conn:
        res1 = await transition_claim_status(
            conn,
            claim_id,
            ClaimStatus.VERIFICATION_IN_PROGRESS,
            actor_id="WORKER-1",
            actor_role="system",
            reason="Picked up by evidence worker",
            expected_current_state=ClaimStatus.INTAKE_CONFIRMED,
        )
        assert res1["to_status"] == ClaimStatus.VERIFICATION_IN_PROGRESS.value

        res2 = await transition_claim_status(
            conn,
            claim_id,
            ClaimStatus.DOSSIER_READY,
            actor_id="SYSTEM",
            actor_role="system",
            reason="Dossier compiled",
        )
        assert res2["to_status"] == ClaimStatus.DOSSIER_READY.value

    async with get_db_tx() as conn:
        status_in_db = await conn.fetchval("SELECT status FROM claims WHERE id = $1", claim_id)
        events = await conn.fetch(
            "SELECT from_status, status, actor_role, reason FROM claim_status_events WHERE claim_id = $1 ORDER BY id",
            claim_id,
        )
        audits = await conn.fetch(
            "SELECT action, details FROM audit_logs WHERE claim_id = $1 AND action = 'CLAIM_STATUS_TRANSITION'",
            claim_id,
        )
        assert status_in_db == ClaimStatus.DOSSIER_READY.value
        assert any(e["from_status"] == "intake_confirmed" and e["status"] == "verification_in_progress" for e in events)
        assert any(e["from_status"] == "verification_in_progress" and e["status"] == "dossier_ready" for e in events)
        assert len(audits) == 2


def test_no_direct_claims_status_update_outside_state_machine():
    """Static + runtime guard proving `UPDATE claims SET ... status` is forbidden outside `state_machine.py`."""
    from app.database import _ALLOWED_CLAIM_UPDATE_COLS

    assert "status" not in _ALLOWED_CLAIM_UPDATE_COLS
    pattern = re.compile(
        r"UPDATE\s+claims\s+SET\s+(?:(?!WHERE|\"\"\"|\"|').)*?\bstatus\s*=",
        re.IGNORECASE | re.DOTALL,
    )
    offenders: list[str] = []
    for py_file in sorted(BACKEND_APP_DIR.rglob("*.py")):
        rel = py_file.relative_to(BACKEND_APP_DIR).as_posix()
        if rel == "claims/state_machine.py":
            continue
        text = py_file.read_text(encoding="utf-8")
        if pattern.search(text):
            offenders.append(rel)
    assert offenders == [], f"Direct UPDATE claims SET status forbidden outside state_machine.py: {offenders}"


@pytest.mark.asyncio
async def test_canonical_dossier_schema_and_mock_adapters_contract():
    """Validate generated Canonical Dossier v1.0.0 against Draft 2020-12 schema and all 3 adapters."""
    claim_id = f"CS-SCH-{uuid4().hex[:6].upper()}"
    now = datetime.now(timezone.utc)
    rec = ClaimRecord(
        id=claim_id,
        customer_id="USR-100001",
        organisation_id="ORG-DEFAULT",
        policy_reference="MOT-2026-KA-4444",
        incident_location="Mysuru",
        incident_date="2026-12-02",
        vehicle_type="car",
        damage_description="Rear tail-lamp cracked",
        transcript="Rear light cracked at signal",
        status=ClaimStatus.INTAKE_CONFIRMED,
        created_at=now,
        updated_at=now,
    )
    await insert_claim(rec)

    rpt = await generate_claim_dossier_and_report(claim_id, requesting_user_id="USR-100001")
    canonical = rpt["canonical_schema"]
    assert canonical["schema_version"] == "1.0.0"
    validate_canonical_dossier(canonical)

    for adapter_id in INSURER_ADAPTER_CATALOG:
        adapter = get_adapter(adapter_id)
        mapped = adapter.map_canonical(canonical)
        assert isinstance(mapped, dict) and len(mapped) >= 4
        ack = await adapter.submit_dossier(canonical, f"idem-{claim_id}-{adapter_id}")
        assert ack.recipient == adapter_id
        assert ack.submission_id.startswith("DEMO-SUB-")

    # Negative schema checks
    bad_ver = dict(canonical, schema_version="2.0.0")
    with pytest.raises(CanonicalSchemaValidationError):
        validate_canonical_dossier(bad_ver)

    bad_extra = dict(canonical, unexpected_extra_key="evil")
    with pytest.raises(CanonicalSchemaValidationError):
        validate_canonical_dossier(bad_extra)

    missing_req = dict(canonical)
    missing_req.pop("policy")
    with pytest.raises(CanonicalSchemaValidationError):
        validate_canonical_dossier(missing_req)
