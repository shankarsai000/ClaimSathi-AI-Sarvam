"""
ClaimSathi AI – Intelligent Insurance Claims Assistance & Evidence Integrity Platform
Complete 7-Phase API Architecture:
1. Customer Platform & Claims Vault (/api/auth)
2. Claim Intelligence Engine (/api/voice, /api/claims)
3. Evidence Integrity Engine (/api/evidence)
4. Claim Documentation Engine & Mock Insurer Gateway (/api/claims/{id}/report, /api/claims/{id}/submit-insurer)
5. Observability, Tracing, Metrics & Cost Ledger (/metrics, /api/v1/admin/cost-metrics)
"""

import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from .config import get_settings
from .database import close_db_pool, get_db_conn, get_report_by_id, init_db, open_db_pool
from .observability import (
    admin_metrics_router,
    configure_structured_logging,
    get_current_trace_id,
    metrics_router,
    observe_http_request,
    setup_tracing,
)
from .routes import health, claims, voice, auth, evidence, insurer_callbacks, reviewer, registries, organisations, telephony, documents

configure_structured_logging()


class ObservabilityASGIMiddleware:
    """Pure ASGI middleware recording HTTP latency metrics and X-Trace-Id without BaseHTTPMiddleware overhead."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status_code = 500
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        trace_id = get_current_trace_id()
        trace_header_bytes = trace_id.encode("ascii") if trace_id else None

        async def _send_wrapper(message):
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 500))
                if trace_header_bytes:
                    headers = list(message.get("headers") or ())
                    if not any(k.lower() == b"x-trace-id" for k, _ in headers):
                        headers.append((b"x-trace-id", trace_header_bytes))
                        message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, _send_wrapper)
        finally:
            route_obj = scope.get("route")
            route_label = getattr(route_obj, "path", None) or path
            if route_label != "/metrics":
                observe_http_request(method, route_label, status_code, time.perf_counter() - started)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    settings.validate_production_configuration()
    await open_db_pool()
    try:
        await init_db()
        yield
    finally:
        await close_db_pool()


app = FastAPI(
    title="ClaimSathi AI – Intelligent Insurance Claims & Evidence Integrity Platform",
    description=(
        "Multilingual, voice-first insurance claims platform with C2PA/SynthID provenance screening, "
        "SHA-256 & 64-bit DCT perceptual hash duplicate detection, 9-section Dossier PDF/JSON generation, "
        "Customer Claims Vault, and Mock Insurer Integration Gateway."
    ),
    version="1.0.0-mvp",
    lifespan=lifespan,
)

settings = get_settings()

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(ObservabilityASGIMiddleware)

app.include_router(metrics_router)
app.include_router(auth.jwks_router)
app.include_router(health.router, prefix="/api")
app.include_router(auth.router, prefix="/api")
app.include_router(claims.router, prefix="/api")
app.include_router(claims.v1_claims_router, prefix="/api")
app.include_router(insurer_callbacks.v1_callbacks_router, prefix="/api")
app.include_router(voice.router, prefix="/api")
app.include_router(voice.v1_voice_router, prefix="/api")
app.include_router(evidence.router, prefix="/api")
app.include_router(evidence.v1_evidence_router, prefix="/api")
app.include_router(reviewer.v1_reviewer_router, prefix="/api")
app.include_router(registries.v1_registries_router, prefix="/api")
app.include_router(organisations.v1_organisations_router, prefix="/api")
app.include_router(telephony.v1_telephony_router, prefix="/api")
app.include_router(documents.router, prefix="/api")
app.include_router(admin_metrics_router, prefix="/api")


async def _verify_dossier_receipt(report_id: str, head: Optional[str]):
    report = await get_report_by_id(report_id)
    if not report:
        raise HTTPException(status_code=404, detail=f"Dossier report '{report_id}' not found.")

    head_hash = report.get("ledger_head_hash")
    head_seq = report.get("ledger_head_seq")
    head_matches: Optional[bool] = None
    if head:
        q_head = head.strip().lower()
        if head_hash and head_hash.lower() == q_head:
            head_matches = True
        elif head_seq is not None:
            async with get_db_conn() as conn:
                matched_seq = await conn.fetchval(
                    "SELECT head_seq FROM evidence_ledger_heads WHERE LOWER(TRIM(head_hash)) = $1 AND head_seq <= $2 LIMIT 1",
                    q_head,
                    int(head_seq),
                )
            head_matches = matched_seq is not None
        else:
            head_matches = False

    return {
        "report_id": report["report_id"],
        "version": report["version"],
        "pdf_standard": "PDF/A-3B",
        "pdf_sha256": report.get("pdf_sha256"),
        "canonical_sha256": report.get("canonical_sha256"),
        "ledger_head_seq": head_seq,
        "ledger_head_hash": head_hash,
        "ledger_kms_anchor_id": report.get("ledger_kms_anchor_id"),
        "ledger_worm_s3_key": report.get("ledger_worm_s3_key"),
        "signature_algorithm": report.get("signature_algorithm"),
        "signing_cert_fingerprint_sha256": report.get("signing_cert_fingerprint_sha256"),
        "head_hash_matches_query": head_matches,
        "generated_at": report.get("generated_at"),
        "note": "Non-PII cryptographic verification receipt only.",
    }


@app.get("/api/v1/languages")
async def get_supported_languages_endpoint():
    """Authoritative Language Capability Matrix gate [S3.8]."""
    from .i18n import PRIVACY_NOTICE_VERSION, get_language_matrix

    all_langs = get_language_matrix(enabled_only=False)
    enabled_langs = [row for row in all_langs if row["enabled_for_users"]]
    return {
        "default_language": "en-IN",
        "auto_detect_supported": True,
        "privacy_notice_version": PRIVACY_NOTICE_VERSION,
        "enabled_languages": enabled_langs,
        "all_languages": all_langs,
    }


@app.get("/verify/{report_id}")
async def verify_dossier_public(
    report_id: str,
    head: Optional[str] = Query(None, description="Optional ledger head SHA-256 hash to verify"),
):
    return await _verify_dossier_receipt(report_id, head)


@app.get("/api/verify/{report_id}")
async def verify_dossier_api(
    report_id: str,
    head: Optional[str] = Query(None, description="Optional ledger head SHA-256 hash to verify"),
):
    return await _verify_dossier_receipt(report_id, head)


# Serve the built PWA from the same origin (present in the Docker image; absent in local dev).
# Registered last so every API route above takes precedence.
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"

if (FRONTEND_DIST / "index.html").is_file():

    @app.get("/{full_path:path}", include_in_schema=False)
    async def serve_frontend(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        candidate = (FRONTEND_DIST / full_path).resolve()
        if candidate.is_file() and candidate.is_relative_to(FRONTEND_DIST):
            return FileResponse(candidate)
        return FileResponse(FRONTEND_DIST / "index.html")


# Instrument outermost so OpenTelemetry spans wrap custom middleware & handlers
setup_tracing(app, service_name="claimsathi-api")
