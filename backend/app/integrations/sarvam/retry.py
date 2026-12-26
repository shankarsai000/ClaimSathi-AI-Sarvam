"""Bounded exponential-backoff retry helper for Sarvam AI calls."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Awaitable, Callable, TypeVar

from .errors import (
    SarvamAuthenticationError,
    SarvamError,
    SarvamInvalidRequestError,
    SarvamInvalidResponseError,
    SarvamNotConfiguredError,
    SarvamRateLimitError,
    SarvamUnavailableError,
    map_exception,
)

logger = logging.getLogger("claimsathi.integrations.sarvam.retry")
T = TypeVar("T")


def is_retryable(err: SarvamError) -> bool:
    """Retry only transient availability, timeout, or 429 rate-limit failures."""
    if isinstance(err, (SarvamNotConfiguredError, SarvamAuthenticationError, SarvamInvalidRequestError, SarvamInvalidResponseError)):
        return False
    if isinstance(err, SarvamRateLimitError):
        return err.status_code == 429
    return isinstance(err, SarvamUnavailableError)


async def with_retry(
    operation: str,
    fn: Callable[[], Awaitable[T]],
    *,
    max_retries: int = 2,
    base_delay_seconds: float = 0.25,
    max_delay_seconds: float = 2.5,
) -> T:
    """Execute async callable `fn` with bounded retries on transient Sarvam errors."""
    attempts = max(0, int(max_retries)) + 1
    last_err: SarvamError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            mapped = map_exception(exc, operation=operation)
            last_err = mapped
            if attempt >= attempts or not is_retryable(mapped):
                raise mapped from None
            delay = min(max_delay_seconds, base_delay_seconds * (2 ** (attempt - 1)))
            jitter = random.uniform(0.0, delay * 0.25)
            logger.warning(
                "Sarvam %s transient failure (attempt %d/%d, code=%s); retrying in %.2fs.",
                operation,
                attempt,
                attempts,
                mapped.code,
                delay + jitter,
            )
            await asyncio.sleep(delay + jitter)
    assert last_err is not None
    raise last_err
