"""PII- & Secret-Scrubbing Structured JSON Logger [S2.10][G-17].

Reuses deterministic Indian motor-claim identifier patterns from `app.privacy.redactor`
and extends them with email, JWT, session cookie, Authorization header, and API key
redaction so structured JSON logs emitted to stdout contain zero leaked PII or secrets.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Optional, TextIO

from ..privacy.redactor import (
    _ACCT_CONTEXT_RE,
    _ACCT_STANDALONE_RE,
    _DL_RE,
    _IFSC_RE,
    _PHONE_RE,
    _POLICY_CONTEXT_RE,
    _POLICY_PREFIX_RE,
    _VEH_REG_BH_RE,
    _VEH_REG_INDIC_RE,
    _VEH_REG_SPOKEN_RE,
    _VEH_REG_STD_RE,
)
from .tracing import get_current_span_id, get_current_trace_id

_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.\-])")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\b")
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_\-])(?:AIza[0-9A-Za-z_\-]{20,}|gsk_[0-9A-Za-z_\-]{16,}|sk-[0-9A-Za-z_\-]{16,}|sb_secret_[0-9A-Za-z_\-]{12,})(?![A-Za-z0-9_\-])"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*")
_COOKIE_KV_RE = re.compile(
    r"(?i)\b(claimsathi_refresh_token|claimsathi_csrf|sessionid|refresh_token|access_token)\s*=\s*[^\s;,\"'}]+"
)
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(set-cookie|cookie|authorization|x-api-key-id|x-api-key|x-csrf-token|api_key|api-key|apikey|password|passwd|client_secret|secret)\s*([:=])\s*(['\"]?)[^\s,;\"'}]+\3"
)

_SAFE_ID_KEYS = frozenset(
    {
        "trace_id",
        "span_id",
        "job_id",
        "claim_id",
        "evidence_id",
        "outbox_id",
        "entry_id",
        "organisation_id",
        "org_id",
        "worker_id",
    }
)
_SAFE_ID_VALUE_RE = re.compile(r"^[A-Za-z0-9._:\-/]{1,80}$")

_SAFE_KEY_NAMES = _SAFE_ID_KEYS | frozenset(
    {
        "timestamp",
        "level",
        "logger",
        "message",
        "stage",
        "status",
        "method",
        "path",
        "route",
        "status_code",
        "duration_ms",
        "provider",
        "model",
        "exception",
    }
)

_SENSITIVE_KEY_TOKENS = (
    "phone",
    "mobile",
    "email",
    "password",
    "passwd",
    "token",
    "cookie",
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "bank_account",
    "account_number",
    "driver_license",
    "license_number",
    "policy_number",
    "policy_ref",
    "registration",
    "plate",
    "ifsc",
    "aadhaar",
    "pan_number",
)

_STANDARD_LOG_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "message",
        "asctime",
        "taskName",
        "trace_id",
        "span_id",
    }
)


def _is_sensitive_key(key_name: Optional[str]) -> bool:
    if not key_name:
        return False
    low = key_name.strip().lower()
    if low in _SAFE_KEY_NAMES:
        return False
    return any(tok in low for tok in _SENSITIVE_KEY_TOKENS)


def scrub_pii_and_secrets(text: str) -> str:
    """Deterministically redact Indian motor-claim PII and security secrets from free text."""
    if not text:
        return text

    out = str(text)
    out = _BEARER_RE.sub("Bearer [REDACTED_SECRET]", out)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _API_KEY_RE.sub("[REDACTED_API_KEY]", out)
    out = _COOKIE_KV_RE.sub(lambda m: f"{m.group(1)}=[REDACTED_SECRET]", out)
    out = _HEADER_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED_SECRET]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    out = _DL_RE.sub("[REDACTED_DL]", out)
    out = _POLICY_PREFIX_RE.sub("[REDACTED_POLICY]", out)
    out = _POLICY_CONTEXT_RE.sub(
        lambda m: m.group(0).replace(m.group(1), "[REDACTED_POLICY]"),
        out,
    )
    out = _VEH_REG_STD_RE.sub("[REDACTED_PLATE]", out)
    out = _VEH_REG_BH_RE.sub("[REDACTED_PLATE]", out)
    out = _VEH_REG_SPOKEN_RE.sub("[REDACTED_PLATE]", out)
    out = _VEH_REG_INDIC_RE.sub("[REDACTED_PLATE]", out)
    out = _IFSC_RE.sub("[REDACTED_IFSC]", out)
    out = _ACCT_CONTEXT_RE.sub(
        lambda m: m.group(0).replace(m.group(1), "[REDACTED_ACCT]"),
        out,
    )
    out = _PHONE_RE.sub("[REDACTED_PHONE]", out)
    out = _ACCT_STANDALONE_RE.sub("[REDACTED_ACCT]", out)
    return out


def scrub_structured_value(value: Any, key_name: Optional[str] = None) -> Any:
    """Recursively scrub dict/list/scalar payloads for safe JSON log emission."""
    if _is_sensitive_key(key_name):
        return "[REDACTED_FIELD]"
    if (
        key_name
        and key_name.strip().lower() in _SAFE_ID_KEYS
        and isinstance(value, str)
        and _SAFE_ID_VALUE_RE.match(value.strip())
    ):
        return value.strip()
    if isinstance(value, str):
        return scrub_pii_and_secrets(value)
    if isinstance(value, dict):
        return {str(k): scrub_structured_value(v, key_name=str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_structured_value(item) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return scrub_pii_and_secrets(str(value))


class PiiScrubbingFilter(logging.Filter):
    """Attaches active OpenTelemetry trace/span IDs and scrubs PII from record messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = scrub_pii_and_secrets(rendered)
        record.args = ()
        if not getattr(record, "trace_id", None):
            record.trace_id = get_current_trace_id()
        if not getattr(record, "span_id", None):
            record.span_id = get_current_span_id()
        return True


class PiiScrubbingJsonFormatter(logging.Formatter):
    """Formats every log record as a single-line scrubbed JSON object with trace correlation."""

    def format(self, record: logging.LogRecord) -> str:
        try:
            raw_msg = record.getMessage()
        except Exception:
            raw_msg = str(record.msg)

        payload: Dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub_pii_and_secrets(raw_msg),
            "trace_id": getattr(record, "trace_id", None) or get_current_trace_id(),
            "span_id": getattr(record, "span_id", None) or get_current_span_id(),
        }

        if record.exc_info:
            payload["exception"] = scrub_pii_and_secrets(self.formatException(record.exc_info))
        elif record.exc_text:
            payload["exception"] = scrub_pii_and_secrets(str(record.exc_text))

        for key, value in record.__dict__.items():
            if key in _STANDARD_LOG_ATTRS or key.startswith("_"):
                continue
            payload[key] = scrub_structured_value(value, key_name=key)

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_structured_logging(
    level: int = logging.INFO,
    stream: Optional[TextIO] = None,
) -> logging.Handler:
    """Configure `claimsathi` logger hierarchy for PII-scrubbed JSON stdout logging (idempotent)."""
    target_logger = logging.getLogger("claimsathi")
    target_logger.setLevel(level)

    for existing in target_logger.handlers:
        if getattr(existing, "_claimsathi_json_handler", False):
            existing.setLevel(level)
            if stream is not None and isinstance(existing, logging.StreamHandler):
                existing.setStream(stream)
            return existing

    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setLevel(level)
    handler.addFilter(PiiScrubbingFilter())
    handler.setFormatter(PiiScrubbingJsonFormatter())
    handler._claimsathi_json_handler = True  # type: ignore[attr-defined]
    target_logger.addHandler(handler)
    # Keep propagation enabled so pytest caplog still observes records
    target_logger.propagate = True
    return handler
