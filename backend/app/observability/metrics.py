"""Prometheus Metrics Registry & Helpers for ClaimSathi AI [S2.10][G-17].

Tracks stage latency histograms, HTTP API latency histograms, async queue depth gauges
(`evidence_jobs` & `outbox_events`), provider failures, verdict mix (`PASS`/`REVIEW`/`REJECT`),
and cumulative metered INR cost.
"""

from __future__ import annotations

import logging
from typing import Dict

from prometheus_client import REGISTRY, Counter, Gauge, Histogram

logger = logging.getLogger("claimsathi.observability.metrics")

_CANONICAL_EVIDENCE_JOB_STATUSES = (
    "queued",
    "processing",
    "succeeded",
    "failed_retryable",
    "dead_letter",
)

_CANONICAL_OUTBOX_STATUSES = (
    "pending",
    "processing",
    "dispatched",
    "failed_retryable",
    "dead_letter",
)


def _get_or_create_metric(metric_cls, name: str, documentation: str, labelnames=(), **kwargs):
    existing = getattr(REGISTRY, "_names_to_collectors", {}).get(name)
    if existing is not None:
        return existing
    if name.endswith("_total"):
        base_existing = getattr(REGISTRY, "_names_to_collectors", {}).get(name[:-6])
        if base_existing is not None:
            return base_existing
    return metric_cls(name, documentation, labelnames, **kwargs)


STAGE_LATENCY_SECONDS = _get_or_create_metric(
    Histogram,
    "claimsathi_stage_latency_seconds",
    "Latency per ClaimSathi pipeline stage in seconds",
    ["stage", "status"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0),
)

HTTP_REQUEST_DURATION_SECONDS = _get_or_create_metric(
    Histogram,
    "claimsathi_http_request_duration_seconds",
    "HTTP API request latency in seconds",
    ["method", "route", "status_code"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.3, 0.5, 1.0, 2.5, 5.0),
)

EVIDENCE_QUEUE_DEPTH = _get_or_create_metric(
    Gauge,
    "claimsathi_evidence_queue_depth",
    "Current evidence_jobs row count by status",
    ["status"],
)

OUTBOX_QUEUE_DEPTH = _get_or_create_metric(
    Gauge,
    "claimsathi_outbox_queue_depth",
    "Current outbox_events row count by status",
    ["status"],
)

PROVIDER_FAILURES_TOTAL = _get_or_create_metric(
    Counter,
    "claimsathi_provider_failures_total",
    "Total external or worker provider failures",
    ["stage", "provider", "reason"],
)

EVIDENCE_VERDICTS_TOTAL = _get_or_create_metric(
    Counter,
    "claimsathi_evidence_verdicts_total",
    "Evidence verification verdicts by decision and vehicle type",
    ["verdict", "vehicle_type"],
)

COST_INR_TOTAL = _get_or_create_metric(
    Counter,
    "claimsathi_cost_inr_total",
    "Cumulative metered INR cost by stage and provider",
    ["stage", "provider"],
)


def observe_stage_latency(stage: str, duration_seconds: float, status: str = "ok") -> None:
    STAGE_LATENCY_SECONDS.labels(stage=str(stage), status=str(status)).observe(max(0.0, float(duration_seconds)))


def observe_http_request(method: str, route: str, status_code: int, duration_seconds: float) -> None:
    HTTP_REQUEST_DURATION_SECONDS.labels(
        method=str(method).upper(),
        route=str(route),
        status_code=str(status_code),
    ).observe(max(0.0, float(duration_seconds)))


def record_provider_failure(stage: str, provider: str, reason: str) -> None:
    PROVIDER_FAILURES_TOTAL.labels(
        stage=str(stage),
        provider=str(provider),
        reason=str(reason)[:64],
    ).inc()


def record_verdict_metric(verdict: str, vehicle_type: str = "four_wheeler") -> None:
    norm_verdict = str(verdict or "REVIEW").strip().upper()
    norm_vehicle = str(vehicle_type or "unknown").strip().lower()
    EVIDENCE_VERDICTS_TOTAL.labels(verdict=norm_verdict, vehicle_type=norm_vehicle).inc()


def record_cost_metric(stage: str, provider: str, total_cost_inr: float) -> None:
    val = float(total_cost_inr)
    if val >= 0.0:
        COST_INR_TOTAL.labels(stage=str(stage), provider=str(provider)).inc(val)


async def refresh_queue_depth_gauges() -> None:
    """Query PostgreSQL for live queue depths on `evidence_jobs` and `outbox_events` (best-effort)."""
    from ..database import get_db_conn

    ev_counts: Dict[str, int] = {s: 0 for s in _CANONICAL_EVIDENCE_JOB_STATUSES}
    ob_counts: Dict[str, int] = {s: 0 for s in _CANONICAL_OUTBOX_STATUSES}

    try:
        async with get_db_conn() as conn:
            ev_rows = await conn.fetch("SELECT status, COUNT(*) AS cnt FROM evidence_jobs GROUP BY status")
            for row in ev_rows:
                ev_counts[str(row["status"])] = int(row["cnt"])
            ob_rows = await conn.fetch("SELECT status, COUNT(*) AS cnt FROM outbox_events GROUP BY status")
            for row in ob_rows:
                ob_counts[str(row["status"])] = int(row["cnt"])
    except Exception as exc:
        logger.warning("Could not refresh queue depth gauges: %s", type(exc).__name__)
        return

    for status, cnt in ev_counts.items():
        EVIDENCE_QUEUE_DEPTH.labels(status=status).set(cnt)
    for status, cnt in ob_counts.items():
        OUTBOX_QUEUE_DEPTH.labels(status=status).set(cnt)
