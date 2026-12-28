"""ClaimSathi AI Observability Package [S2.10][G-17].

Provides OpenTelemetry distributed tracing (W3C traceparent propagation),
PII- & secret-scrubbing structured JSON logging, Prometheus metrics, and
the PostgreSQL-backed per-claim INR cost ledger.
"""

from .cost_ledger import (
    DEFAULT_STAGE_PRICING_INR,
    VALID_COST_STAGES,
    get_org_cost_metrics,
    record_cost_entry,
    resolve_unit_cost_inr,
)
from .logging import (
    PiiScrubbingFilter,
    PiiScrubbingJsonFormatter,
    configure_structured_logging,
    scrub_pii_and_secrets,
    scrub_structured_value,
)
from .metrics import (
    COST_INR_TOTAL,
    EVIDENCE_QUEUE_DEPTH,
    EVIDENCE_VERDICTS_TOTAL,
    HTTP_REQUEST_DURATION_SECONDS,
    OUTBOX_QUEUE_DEPTH,
    PROVIDER_FAILURES_TOTAL,
    STAGE_LATENCY_SECONDS,
    observe_http_request,
    observe_stage_latency,
    record_cost_metric,
    record_provider_failure,
    record_verdict_metric,
    refresh_queue_depth_gauges,
)
from .routes import admin_metrics_router, metrics_router
from .tracing import (
    extract_trace_context,
    get_current_span_id,
    get_current_trace_id,
    get_tracer,
    inject_trace_context,
    install_in_memory_span_exporter,
    setup_tracing,
)

__all__ = [
    "COST_INR_TOTAL",
    "DEFAULT_STAGE_PRICING_INR",
    "EVIDENCE_QUEUE_DEPTH",
    "EVIDENCE_VERDICTS_TOTAL",
    "HTTP_REQUEST_DURATION_SECONDS",
    "OUTBOX_QUEUE_DEPTH",
    "PROVIDER_FAILURES_TOTAL",
    "STAGE_LATENCY_SECONDS",
    "VALID_COST_STAGES",
    "PiiScrubbingFilter",
    "PiiScrubbingJsonFormatter",
    "admin_metrics_router",
    "configure_structured_logging",
    "extract_trace_context",
    "get_current_span_id",
    "get_current_trace_id",
    "get_org_cost_metrics",
    "get_tracer",
    "inject_trace_context",
    "install_in_memory_span_exporter",
    "metrics_router",
    "observe_http_request",
    "observe_stage_latency",
    "record_cost_entry",
    "record_cost_metric",
    "record_provider_failure",
    "record_verdict_metric",
    "refresh_queue_depth_gauges",
    "resolve_unit_cost_inr",
    "scrub_pii_and_secrets",
    "scrub_structured_value",
    "setup_tracing",
]
