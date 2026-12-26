"""Privacy and egress residency controls (Day 1 foundation)."""

from .egress_guard import (
    IndiaResidencyViolationError,
    ResidencyTransport,
    assert_egress_allowed,
    create_residency_async_client,
    is_host_allowlisted,
)

__all__ = [
    "IndiaResidencyViolationError",
    "ResidencyTransport",
    "assert_egress_allowed",
    "create_residency_async_client",
    "is_host_allowlisted",
]
