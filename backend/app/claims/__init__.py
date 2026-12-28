"""Claim lifecycle domain logic & finite state machine [S2.5]."""

from .state_machine import (
    ALLOWED_TRANSITIONS,
    CANONICAL_CLAIM_STATES,
    LEGACY_STATUS_MAP,
    TERMINAL_CLAIM_STATES,
    ClaimNotFoundError,
    ClaimStateMachineError,
    InvalidStateTransitionError,
    OptimisticLockError,
    TransitionRule,
    UnauthorizedStateTransitionError,
    normalize_claim_status,
    transition_claim_status,
    validate_transition,
)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "CANONICAL_CLAIM_STATES",
    "LEGACY_STATUS_MAP",
    "TERMINAL_CLAIM_STATES",
    "ClaimNotFoundError",
    "ClaimStateMachineError",
    "InvalidStateTransitionError",
    "OptimisticLockError",
    "TransitionRule",
    "UnauthorizedStateTransitionError",
    "normalize_claim_status",
    "transition_claim_status",
    "validate_transition",
]
