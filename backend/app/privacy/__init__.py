"""Local PII Redaction & Fail-Closed India-Only Residency Egress Guards [S2.8][G-04]."""

from .egress_guard import (
    IndiaResidencyViolationError,
    ResidencyTransport,
    assert_egress_allowed,
    create_residency_async_client,
    is_host_allowlisted,
)
from .redactor import (
    RedactedSpan,
    RedactionResult,
    RedactionSession,
    redact_identifiers,
)

__all__ = [
    "IndiaResidencyViolationError",
    "RedactedSpan",
    "RedactionResult",
    "RedactionSession",
    "ResidencyTransport",
    "assert_egress_allowed",
    "create_residency_async_client",
    "is_host_allowlisted",
    "redact_identifiers",
]
