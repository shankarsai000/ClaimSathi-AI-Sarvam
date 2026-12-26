"""Fail-Closed India-Only Residency Egress Guard & Custom httpx Transport [S2.8][G-04].

When global `INDIA_ONLY_MODE=true` (or `RESIDENCY_MODE=india_only`) or an
organisation's `processing_mode == 'india_only'` is active, every outbound
speech/LLM HTTP client MUST pass through `ResidencyTransport` / `assert_egress_allowed`,
checking the destination host against `INDIA_ENDPOINT_ALLOWLIST` and raising
`IndiaResidencyViolationError` BEFORE opening any socket to non-allowlisted hosts
(e.g., non-allowlisted external hosts outside `INDIA_ENDPOINT_ALLOWLIST`).
"""

from __future__ import annotations

import fnmatch
import logging
from typing import Optional, Sequence
from urllib.parse import urlsplit

import httpx

from ..config import get_settings

logger = logging.getLogger("claimsathi.privacy.egress")


class IndiaResidencyViolationError(RuntimeError):
    """Raised when india_only residency mode blocks an outbound call to a non-allowlisted host."""

    def __init__(
        self,
        *,
        host: str,
        url: str,
        processing_mode: str = "india_only",
        allowlist: Optional[Sequence[str]] = None,
    ) -> None:
        self.host = host
        self.url = url
        self.processing_mode = processing_mode
        self.allowlist = tuple(allowlist or ())
        super().__init__(
            f"Fail-closed India-only residency block: destination host '{host}' "
            f"is not in INDIA_ENDPOINT_ALLOWLIST (processing_mode={processing_mode})."
        )


def is_host_allowlisted(hostname: Optional[str], allowlist: Sequence[str]) -> bool:
    """Return True iff `hostname` matches an exact entry or wildcard domain in `allowlist`."""
    host = (hostname or "").strip().lower().strip("[]")
    if not host:
        return False
    for raw_pattern in allowlist:
        pattern = (raw_pattern or "").strip().lower()
        if not pattern:
            continue
        if pattern == host:
            return True
        if pattern.startswith("*."):
            suffix = pattern[1:]  # ".sarvam.ai"
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif "*" in pattern and fnmatch.fnmatch(host, pattern):
            return True
    return False


def assert_egress_allowed(
    url: str,
    *,
    processing_mode: Optional[str] = None,
    allowlist: Optional[Sequence[str]] = None,
) -> None:
    """
    Fail-closed egress policy check executed BEFORE opening any outbound socket.
    No-op when neither global nor org-level `india_only` mode is active.
    """
    settings = get_settings()
    if not settings.is_india_only_active(org_processing_mode=processing_mode):
        return

    parsed = urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").strip().lower()
    effective_allowlist = (
        list(allowlist) if allowlist is not None else settings.get_effective_india_endpoint_allowlist()
    )

    if not is_host_allowlisted(host, effective_allowlist):
        logger.warning(
            "Blocked outbound request to non-allowlisted host '%s' under india_only residency policy.",
            host or "<empty>",
        )
        raise IndiaResidencyViolationError(
            host=host or "<empty>",
            url=f"{parsed.scheme}://{host}{parsed.path}" if parsed.scheme else str(url),
            processing_mode="india_only",
            allowlist=effective_allowlist,
        )


class ResidencyTransport(httpx.AsyncBaseTransport):
    """
    Custom `httpx.AsyncBaseTransport` wrapper enforcing fail-closed India-only
    endpoint allowlisting BEFORE forwarding any request to the underlying socket transport.
    """

    def __init__(
        self,
        inner: Optional[httpx.AsyncBaseTransport] = None,
        *,
        processing_mode: Optional[str] = None,
        allowlist: Optional[Sequence[str]] = None,
    ) -> None:
        self._inner = inner if inner is not None else httpx.AsyncHTTPTransport()
        self.processing_mode = processing_mode
        self.allowlist = list(allowlist) if allowlist is not None else None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert_egress_allowed(
            str(request.url),
            processing_mode=self.processing_mode,
            allowlist=self.allowlist,
        )
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def create_residency_async_client(
    *,
    timeout: float = 15.0,
    processing_mode: Optional[str] = None,
    inner_transport: Optional[httpx.AsyncBaseTransport] = None,
    allowlist: Optional[Sequence[str]] = None,
) -> httpx.AsyncClient:
    """Create an `httpx.AsyncClient` protected by `ResidencyTransport`."""
    transport = ResidencyTransport(
        inner=inner_transport,
        processing_mode=processing_mode,
        allowlist=allowlist,
    )
    return httpx.AsyncClient(timeout=timeout, transport=transport)
