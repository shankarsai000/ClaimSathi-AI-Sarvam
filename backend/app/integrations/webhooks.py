"""HMAC-SHA256 Signing & Replay-Window Verification for Insurer Webhooks [S2.6][G-09]."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone
from typing import Optional, Tuple

SIGNATURE_HEADER = "X-ClaimSathi-Signature"
TIMESTAMP_HEADER = "X-ClaimSathi-Timestamp"


class WebhookSignatureError(ValueError):
    """Raised when webhook signature header is missing, malformed, or invalid."""


class WebhookReplayError(ValueError):
    """Raised when webhook timestamp is outside the permitted replay window."""


def _parse_timestamp_epoch(raw_timestamp: str) -> float:
    cleaned = (raw_timestamp or "").strip()
    if not cleaned:
        raise WebhookReplayError("Missing X-ClaimSathi-Timestamp header.")
    try:
        return float(cleaned)
    except ValueError:
        pass
    try:
        normalized = cleaned.replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception as exc:
        raise WebhookReplayError(f"Malformed webhook timestamp '{cleaned}'.") from exc


def sign_webhook_payload(
    secret: str,
    raw_body: bytes,
    timestamp: Optional[int | float | str] = None,
) -> Tuple[str, str]:
    """Return `(signature_header, timestamp_str)` for HMAC-SHA256 over `<ts>.<raw_body>`."""
    ts_str = (
        str(int(datetime.now(timezone.utc).timestamp()))
        if timestamp is None
        else str(timestamp).strip()
    )
    msg = ts_str.encode("utf-8") + b"." + raw_body
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return f"sha256={digest}", ts_str


def verify_webhook_signature(
    *,
    secret: str,
    raw_body: bytes,
    signature_header: Optional[str],
    timestamp_header: Optional[str],
    replay_window_seconds: int = 300,
    now_epoch: Optional[float] = None,
) -> Tuple[float, str]:
    """
    Verify timestamp freshness (`|now - timestamp| <= replay_window_seconds`)
    and constant-time HMAC-SHA256 signature (`X-ClaimSathi-Signature`).
    Returns `(event_epoch, payload_sha256_hex)`.
    """
    if not signature_header or not signature_header.strip():
        raise WebhookSignatureError("Missing X-ClaimSathi-Signature header.")

    ts_epoch = _parse_timestamp_epoch(timestamp_header or "")
    current_epoch = datetime.now(timezone.utc).timestamp() if now_epoch is None else float(now_epoch)
    if abs(current_epoch - ts_epoch) > float(max(1, replay_window_seconds)):
        raise WebhookReplayError(
            f"Webhook timestamp outside +/-{replay_window_seconds}s replay window."
        )

    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided_hex = provided[7:].strip().lower()
    else:
        provided_hex = provided.lower()

    ts_raw = (timestamp_header or "").strip().encode("utf-8")
    expected_hex = hmac.new(
        secret.encode("utf-8"),
        ts_raw + b"." + raw_body,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected_hex, provided_hex):
        raise WebhookSignatureError("Invalid webhook HMAC-SHA256 signature.")

    payload_hash = hashlib.sha256(raw_body).hexdigest()
    return ts_epoch, payload_hash
