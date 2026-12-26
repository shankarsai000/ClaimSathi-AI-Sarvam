"""Centralized lazy AsyncSarvamAI client factory protected by ResidencyTransport."""

from __future__ import annotations

import logging
import threading
from typing import Dict, Optional, Tuple

import httpx
from sarvamai import AsyncSarvamAI
from sarvamai.environment import SarvamAIEnvironment

from ...privacy.egress_guard import assert_egress_allowed, create_residency_async_client
from .config import SarvamConfig, get_sarvam_config
from .errors import SarvamNotConfiguredError

logger = logging.getLogger("claimsathi.integrations.sarvam.client")

_lock = threading.Lock()
_clients: Dict[Tuple[str, str, float, Optional[str]], Tuple[AsyncSarvamAI, httpx.AsyncClient]] = {}


def _build_environment(api_base_url: str, stt_ws_url: str) -> SarvamAIEnvironment:
    base = (api_base_url or "https://api.sarvam.ai").rstrip("/")
    ws_origin = stt_ws_url.split("/speech-to-text")[0].rstrip("/") if "/speech-to-text" in stt_ws_url else "wss://api.sarvam.ai"
    if base == "https://api.sarvam.ai" and ws_origin == "wss://api.sarvam.ai":
        return SarvamAIEnvironment.PRODUCTION
    return SarvamAIEnvironment(
        base=base,
        creative=f"{base}/dubbing",
        production=ws_origin,
    )


def get_sarvam_client(
    *,
    processing_mode: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
    config: Optional[SarvamConfig] = None,
) -> AsyncSarvamAI:
    """Return a reusable `AsyncSarvamAI` client wrapped with `ResidencyTransport`.

    Raises `SarvamNotConfiguredError` if Sarvam is disabled or `SARVAM_API_KEY` is missing/placeholder.
    Fails closed via `assert_egress_allowed` when `india_only` mode forbids the configured host.
    """
    cfg = config or get_sarvam_config()
    if not cfg.enabled:
        raise SarvamNotConfiguredError(
            "Sarvam AI integration is disabled (SARVAM_ENABLED=false).",
            code="ai_provider_disabled",
        )
    if not cfg.is_configured or not cfg.api_key:
        raise SarvamNotConfiguredError(
            "Sarvam AI API key is not configured. Set SARVAM_API_KEY in backend environment.",
            code="ai_provider_unavailable",
        )

    assert_egress_allowed(cfg.api_base_url, processing_mode=processing_mode)

    eff_timeout = float(timeout_seconds if timeout_seconds is not None else cfg.timeout_seconds)
    norm_mode = (processing_mode or "").strip().lower() or None
    cache_key = (cfg.api_base_url, cfg.stt_ws_url, eff_timeout, norm_mode)

    with _lock:
        cached = _clients.get(cache_key)
        if cached is not None:
            return cached[0]

        http_client = create_residency_async_client(
            timeout=eff_timeout,
            processing_mode=norm_mode,
        )
        env = _build_environment(cfg.api_base_url, cfg.stt_ws_url)
        client = AsyncSarvamAI(
            environment=env,
            api_subscription_key=cfg.api_key,
            httpx_client=http_client,
            timeout=eff_timeout,
        )
        _clients[cache_key] = (client, http_client)
        logger.debug("Initialized Sarvam AI async client (base=%s, timeout=%.1fs).", cfg.api_base_url, eff_timeout)
        return client


async def reset_sarvam_clients() -> None:
    """Close and clear cached async clients (used on shutdown and in isolated tests)."""
    with _lock:
        entries = list(_clients.values())
        _clients.clear()
    for _client, http_client in entries:
        try:
            await http_client.aclose()
        except Exception:
            pass
