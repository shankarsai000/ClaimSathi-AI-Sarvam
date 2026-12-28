"""OpenTelemetry Distributed Tracing with W3C Trace Context Propagation [S2.10][G-17].

Connects a single 32-hex `trace_id` across:
HTTP API -> PostgreSQL (`asyncpg`) -> `evidence_jobs.trace_context` ->
`EvidenceWorker` -> outbound `httpx` provider calls -> `outbox_events.trace_context` ->
`OutboxDispatcher`.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, Mapping, Optional, Set

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.propagate import extract, inject, set_global_textmap
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from ..config import get_settings

logger = logging.getLogger("claimsathi.observability.tracing")

_PROVIDER: Optional[TracerProvider] = None
_MEMORY_EXPORTER: Optional[InMemorySpanExporter] = None
_MEMORY_EXPORTER_ENABLED = False
_GLOBAL_INSTRUMENTED = False
_INSTRUMENTED_APP_IDS: Set[int] = set()
_TEXTMAP_SET = False


class _ToggleableSpanProcessor(SimpleSpanProcessor):
    """SimpleSpanProcessor that only buffers spans when enabled by tests."""

    def on_end(self, span) -> None:
        if _MEMORY_EXPORTER_ENABLED:
            super().on_end(span)


def _ensure_propagator() -> None:
    global _TEXTMAP_SET
    if not _TEXTMAP_SET:
        set_global_textmap(TraceContextTextMapPropagator())
        _TEXTMAP_SET = True


def _get_or_create_provider(service_name: str = "claimsathi-api") -> TracerProvider:
    global _PROVIDER
    _ensure_propagator()
    if _PROVIDER is not None:
        return _PROVIDER

    current = trace.get_tracer_provider()
    if isinstance(current, TracerProvider):
        _PROVIDER = current
        return _PROVIDER

    settings = get_settings()
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": "2.0.0",
            "deployment.environment": settings.app_env,
        }
    )
    provider = TracerProvider(resource=resource)
    if (os.environ.get("OTEL_CONSOLE_EXPORTER") or "").strip().lower() in ("1", "true", "yes"):
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)
    _PROVIDER = provider
    return provider


def _instrument_global_clients() -> None:
    global _GLOBAL_INSTRUMENTED
    if _GLOBAL_INSTRUMENTED:
        return

    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        HTTPXClientInstrumentor().instrument()
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.warning("Failed to instrument httpx with OpenTelemetry: %s", type(exc).__name__)

    try:
        from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor

        AsyncPGInstrumentor().instrument()
    except Exception as exc:  # pragma: no cover - defensive fallback
        logger.warning("Failed to instrument asyncpg with OpenTelemetry: %s", type(exc).__name__)

    _GLOBAL_INSTRUMENTED = True


def setup_tracing(app: Any = None, *, service_name: str = "claimsathi-api") -> TracerProvider:
    """Idempotently initialize OpenTelemetry TracerProvider, W3C propagator, and instrumentors."""
    provider = _get_or_create_provider(service_name=service_name)
    _instrument_global_clients()

    if app is not None and id(app) not in _INSTRUMENTED_APP_IDS:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(
                app,
                tracer_provider=provider,
                excluded_urls="/metrics,/api/health",
            )
            _INSTRUMENTED_APP_IDS.add(id(app))
        except Exception as exc:  # pragma: no cover - defensive fallback
            logger.warning("Failed to instrument FastAPI app with OpenTelemetry: %s", type(exc).__name__)

    return provider


def install_in_memory_span_exporter() -> InMemorySpanExporter:
    """Attach (once), enable, and return a singleton InMemorySpanExporter for deterministic testing."""
    global _MEMORY_EXPORTER, _MEMORY_EXPORTER_ENABLED
    provider = _get_or_create_provider()
    if _MEMORY_EXPORTER is None:
        _MEMORY_EXPORTER = InMemorySpanExporter()
        provider.add_span_processor(_ToggleableSpanProcessor(_MEMORY_EXPORTER))
    _MEMORY_EXPORTER_ENABLED = True
    return _MEMORY_EXPORTER


def disable_in_memory_span_exporter() -> None:
    """Disable & clear the test InMemorySpanExporter so subsequent load tests have zero lock overhead."""
    global _MEMORY_EXPORTER_ENABLED
    _MEMORY_EXPORTER_ENABLED = False
    if _MEMORY_EXPORTER is not None:
        _MEMORY_EXPORTER.clear()


def get_tracer(name: str = "claimsathi") -> Tracer:
    _ensure_propagator()
    return trace.get_tracer(name)


def inject_trace_context(carrier: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Inject active W3C `traceparent`/`tracestate` headers into a plain JSON-serializable dict."""
    _ensure_propagator()
    target: Dict[str, str] = {}
    if carrier:
        for k, v in carrier.items():
            if isinstance(k, str) and isinstance(v, str):
                target[k] = v
    inject(target)
    return target


def extract_trace_context(carrier: Optional[Mapping[str, Any]]) -> Context:
    """Extract a parent OpenTelemetry Context from a stored JSONB dict or header mapping."""
    _ensure_propagator()
    if not carrier or not isinstance(carrier, Mapping):
        return Context()
    clean: Dict[str, str] = {}
    for k, v in carrier.items():
        if isinstance(k, str) and isinstance(v, str) and v.strip():
            clean[k.lower()] = v.strip()
    if not clean:
        return Context()
    return extract(clean)


def get_current_trace_id() -> Optional[str]:
    """Return active 32-char lowercase hex trace_id, or None if no valid span is active."""
    span = trace.get_current_span()
    if span is None:
        return None
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid or ctx.trace_id == 0:
        return None
    return format(ctx.trace_id, "032x")


def get_current_span_id() -> Optional[str]:
    """Return active 16-char lowercase hex span_id, or None if no valid span is active."""
    span = trace.get_current_span()
    if span is None:
        return None
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid or ctx.span_id == 0:
        return None
    return format(ctx.span_id, "016x")
