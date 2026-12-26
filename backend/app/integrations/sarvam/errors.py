"""Structured error hierarchy and HTTP exception mapping for Sarvam AI."""

from __future__ import annotations

from typing import Optional

import httpx
from fastapi import HTTPException

try:
    from sarvamai.core.api_error import ApiError as SarvamApiError
except Exception:  # pragma: no cover - defensive fallback if SDK layout changes
    SarvamApiError = None  # type: ignore[assignment,misc]


class SarvamError(RuntimeError):
    """Base exception for all Sarvam AI integration failures."""

    code: str = "sarvam_error"
    status_code: int = 502

    def __init__(self, message: str, *, status_code: Optional[int] = None, code: Optional[str] = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = int(status_code)
        if code is not None:
            self.code = code


class SarvamNotConfiguredError(SarvamError):
    """Raised when SARVAM_API_KEY is missing/placeholder or Sarvam is disabled."""

    code = "ai_provider_unavailable"
    status_code = 503


class SarvamUnavailableError(SarvamError):
    """Raised on network failures, timeouts, or upstream 5xx errors."""

    code = "ai_provider_unavailable"
    status_code = 503


class SarvamRateLimitError(SarvamError):
    """Raised when Sarvam returns HTTP 429 or quota/credit exhaustion (402)."""

    code = "ai_provider_rate_limited"
    status_code = 429


class SarvamAuthenticationError(SarvamError):
    """Raised on HTTP 401/403 from Sarvam."""

    code = "ai_provider_auth_failed"
    status_code = 503


class SarvamInvalidResponseError(SarvamError):
    """Raised when Sarvam returns empty, malformed, or schema-invalid output."""

    code = "ai_provider_invalid_response"
    status_code = 502


class SarvamInvalidRequestError(SarvamError):
    """Raised on HTTP 400/422 validation errors (e.g. invalid speaker or audio)."""

    code = "ai_provider_bad_request"
    status_code = 400


def map_exception(exc: BaseException, *, operation: str = "sarvam") -> SarvamError:
    """Map SDK, httpx, or timeout exceptions into a sanitized SarvamError.

    Never embeds API keys, authorization headers, document contents, or raw payloads.
    """
    if isinstance(exc, SarvamError):
        return exc

    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return SarvamUnavailableError(
            f"Sarvam AI {operation} request timed out.",
            status_code=504,
            code="ai_provider_timeout",
        )

    if isinstance(exc, httpx.ConnectError):
        return SarvamUnavailableError(
            f"Unable to connect to Sarvam AI during {operation}.",
            status_code=503,
            code="ai_provider_unavailable",
        )

    if isinstance(exc, httpx.HTTPStatusError):
        return _map_status_code(exc.response.status_code, operation=operation)

    if SarvamApiError is not None and isinstance(exc, SarvamApiError):
        sc = getattr(exc, "status_code", None)
        if isinstance(sc, int):
            return _map_status_code(sc, operation=operation)
        return SarvamUnavailableError(
            f"Sarvam AI {operation} failed ({type(exc).__name__}).",
            status_code=503,
        )

    return SarvamUnavailableError(
        f"Sarvam AI {operation} failed ({type(exc).__name__}).",
        status_code=503,
    )


def _map_status_code(status_code: int, *, operation: str) -> SarvamError:
    if status_code in (401, 403):
        return SarvamAuthenticationError(
            f"Sarvam AI authentication failed during {operation}. Verify SARVAM_API_KEY configuration.",
            status_code=503,
            code="ai_provider_auth_failed",
        )
    if status_code == 402:
        return SarvamRateLimitError(
            f"Sarvam AI account credits exhausted during {operation}.",
            status_code=402,
            code="ai_provider_quota_exhausted",
        )
    if status_code == 429:
        return SarvamRateLimitError(
            f"Sarvam AI rate limit exceeded during {operation}. Please retry shortly.",
            status_code=429,
            code="ai_provider_rate_limited",
        )
    if status_code in (400, 404, 413, 415, 422):
        return SarvamInvalidRequestError(
            f"Sarvam AI rejected the {operation} request (HTTP {status_code}).",
            status_code=400 if status_code != 413 else 413,
            code="ai_provider_bad_request",
        )
    if 500 <= status_code <= 599:
        return SarvamUnavailableError(
            f"Sarvam AI service error during {operation} (HTTP {status_code}).",
            status_code=503,
            code="ai_provider_unavailable",
        )
    return SarvamError(
        f"Sarvam AI {operation} returned unexpected HTTP {status_code}.",
        status_code=502,
    )


def to_http_exception(exc: BaseException, *, operation: str = "sarvam") -> HTTPException:
    """Convert any Sarvam failure into a controlled, sanitized FastAPI HTTPException."""
    mapped = map_exception(exc, operation=operation)
    return HTTPException(
        status_code=mapped.status_code,
        detail={
            "code": mapped.code,
            "provider": "sarvam",
            "operation": operation,
            "message": str(mapped),
        },
    )
