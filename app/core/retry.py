"""Shared retry helper for every network call VersionPilot makes.

The GitHub, PyPI and OSV lookups in this folder wrap their HTTP request in
run_with_retry, so a brief network hiccup or a busy server does not fail the
whole scan. A non-retryable HTTP error (such as a 404) is passed straight
back to the caller, so "not found" can be told apart from a failed lookup.
Main entry points: run_with_retry and the RetryError it raises.
"""

from __future__ import annotations

import random
import time
from typing import Callable, TypeVar
from urllib.error import HTTPError, URLError

T = TypeVar("T")


class RetryError(Exception):
    """Raised when run_with_retry gives up on an operation.

    This happens when every try failed with a temporary error, or right away
    when a non-HTTP error is not worth retrying (for example a reply that is
    not valid JSON). The original error is attached as ``__cause__`` and the
    number of tries actually made is in ``attempts``. A non-retryable HTTP
    error such as a 404 is not wrapped: run_with_retry raises the HTTPError
    itself, so callers can check its status code.
    """

    def __init__(self, message: str, attempts: int) -> None:
        """Store the message and how many tries were made before giving up."""
        super().__init__(message)
        self.attempts = attempts


def _is_retryable(exc: Exception) -> bool:
    """Return True when an error is likely temporary and worth another try.

    Network errors, timeouts, HTTP 429 (rate limited, "too many requests") and
    HTTP 5xx (server-side errors) are retried. Everything else, such as a 404
    "not found", is not.
    """
    # HTTPError is a kind of URLError, so it has to be checked first;
    # otherwise every HTTP error, 404 included, would count as a network error.
    if isinstance(exc, HTTPError):
        return exc.code == 429 or 500 <= exc.code <= 599

    if isinstance(exc, (URLError, TimeoutError)):
        return True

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
        HTTPError: Right away, without retrying, for an HTTP status that is not
            temporary (for example 404 "not found" or 403 "forbidden").
        RetryError: If every try failed with a temporary error, or a non-HTTP
            error was not worth retrying. The message gives the number of
            tries actually made and the last error.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    attempt = 0
    while True:
        attempt += 1
        try:
            return operation()
        except HTTPError as exc:
            # A 404 or similar answer will not change on a retry, and callers
            # need the status code, so pass the error through untouched.
            if not _is_retryable(exc):
                raise
            last_exc: Exception = exc
        except Exception as exc:  # noqa: BLE001
            last_exc = exc

        if attempt >= max_attempts or not _is_retryable(last_exc):
            noun = "attempt" if attempt == 1 else "attempts"
            raise RetryError(
                f"Operation failed after {attempt} {noun}: {last_exc}",
                attempts=attempt,
            ) from last_exc

        # Exponential backoff with light jitter.
        delay = base_delay_seconds * (2 ** (attempt - 1))
        jitter = random.uniform(0.0, delay * 0.1)
        time.sleep(delay + jitter)
