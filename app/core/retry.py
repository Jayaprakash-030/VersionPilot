"""Shared retry helper for every network call VersionPilot makes.

The GitHub, PyPI and OSV lookups in this folder wrap their HTTP request in
run_with_retry, so a brief network hiccup or a busy server does not fail the
whole scan. Main entry points: run_with_retry and the RetryError it raises.
"""

from __future__ import annotations

import random
import time
from typing import Callable, TypeVar
from urllib.error import HTTPError, URLError

T = TypeVar("T")


class RetryError(Exception):
    """Raised when run_with_retry gives up on an operation.

    This happens after the last attempt fails, and also right away when the
    error is not worth retrying (for example an HTTP 404). The original error
    is attached as ``__cause__``, so callers that want the real reason (such
    as a 404) must look there; the HTTPError itself never escapes.
    """
    pass


def _is_retryable(exc: Exception) -> bool:
    """Return True when an error is likely temporary and worth another try.

    Network errors, timeouts, HTTP 429 (rate limited, "too many requests") and
    HTTP 5xx (server-side errors) are retried. Everything else, such as a 404
    "not found", is not.
    """
    if isinstance(exc, (URLError, TimeoutError)):
        return True

    if isinstance(exc, HTTPError):
        return exc.code == 429 or 500 <= exc.code <= 599

    return False


def run_with_retry(
    operation: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay_seconds: float = 0.2,
) -> T:
    """Run an operation, retrying temporary failures with exponential backoff.

    Exponential backoff means waiting longer after each failed try (0.2s, then
    0.4s with the defaults), plus a small random "jitter" of up to 10% so many
    clients do not retry at the same instant.

    Args:
        operation: A function with no arguments that does the work, usually
            one HTTP request, and returns its result.
        max_attempts: How many times to try in total. Must be at least 1.
        base_delay_seconds: The wait before the second try; it doubles each time.

    Returns:
        Whatever ``operation`` returns on its first successful try.

    Raises:
        ValueError: If ``max_attempts`` is less than 1.
        RetryError: If every try failed, or an error was not retryable. Any
            error, not just network ones, ends up wrapped this way. The message
            always says "after {max_attempts} attempts", even when it stopped
            early on a non-retryable error.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    last_exc: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt >= max_attempts or not _is_retryable(exc):
                break

            # Exponential backoff with light jitter.
            delay = base_delay_seconds * (2 ** (attempt - 1))
            jitter = random.uniform(0.0, delay * 0.1)
            time.sleep(delay + jitter)

    raise RetryError(f"Operation failed after {max_attempts} attempts") from last_exc
