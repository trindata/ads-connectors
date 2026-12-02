"""Resilient execution of one Google Ads query: retry, backoff and jitter.

This module runs an operation *reliably*. It does not know what the operation
fetches; the caller passes a zero-argument callable that runs the whole query
(stream fully consumed) and this module consults `classify_exception` to decide
whether each failure is worth another attempt.

There is no request pacing here, unlike ads-meta: Google Ads meters a
developer token by operations per day and by query cost, not by a short-term
score that spacing calls avoids. Throttling is handled when Google signals it.

Dependency direction: this imports from `errors`, never the reverse.
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from typing import TypeVar

from .errors import (
    GoogleFatalError,
    GoogleRateLimitError,
    GoogleRetriesExhaustedError,
    Outcome,
    Verdict,
    classify_exception,
)

T = TypeVar("T")


def compute_backoff(
    attempt: int,
    *,
    base: float = 2.0,
    cap: float = 30.0,
    jitter: tuple[float, float] = (0.5, 1.5),
) -> float:
    """Exponential backoff with a ceiling, multiplied by random jitter.

    Args:
        attempt: 1-based attempt number that just failed.
        base: Exponential base. 2.0 gives 2, 4, 8, 16, ... seconds.
        cap: Maximum seconds before applying jitter.
        jitter: (low, high) multiplier range, sampled uniformly.
    """
    return min(base ** attempt, cap) * random.uniform(*jitter)


def _next_wait(attempt: int, verdict: Verdict) -> float:
    """A quota verdict carries its own wait; anything else uses backoff.

    The server's wait is jittered only upward: coming back early spends
    another call inside the block.
    """
    if verdict.retry_after is not None:
        return verdict.retry_after * random.uniform(1.0, 1.2)
    return compute_backoff(attempt)


def execute_with_retry(
    operation: Callable[[], T],
    *,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    debug: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Run `operation`, retrying transient failures.

    - Success: return what the operation returned.
    - RETRYABLE: wait and try again, unless attempts ran out. A quota error
      waits for the time Google asks; anything else uses backoff + jitter.
    - FATAL: stop immediately; retrying would fail identically.

    Args:
        operation: Zero-arg callable that runs one complete attempt. It must
            be safe to repeat (a read-only query, stream consumed from the
            start each time).
        max_attempts: Total attempts, including the first.
        max_wait: Longest single wait accepted, in seconds. A quota error that
            asks for more fails fast, leaving the retry to the orchestrator.
        debug: Print a line per failed attempt.
        sleep: Injected sleep, so tests never wait for real.

    Returns:
        The operation's result.

    Raises:
        GoogleFatalError: A FATAL verdict was reached.
        GoogleRateLimitError: Still throttled when attempts ran out, or the
            quota wait exceeds `max_wait`. `retry_after` carries Google's wait.
        GoogleRetriesExhaustedError: Transient failures lasted through every
            attempt.
        All three subclass RuntimeError, carry the last verdict and chain the
        original exception.
    """
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be >= 1. Got: {max_attempts}")

    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except Exception as exc:  # noqa: BLE001 - classify_exception decides
            verdict = classify_exception(exc)
            if debug:
                print(f"[attempt {attempt}/{max_attempts}] "
                      f"{verdict.outcome.value}: {verdict.reason}")

            if verdict.outcome is Outcome.FATAL:
                raise GoogleFatalError(
                    f"Fatal failure on attempt {attempt}: {verdict.reason}",
                    verdict=verdict,
                ) from exc

            if attempt == max_attempts:
                message = f"Exhausted {max_attempts} attempts; last: {verdict.reason}"
                if verdict.is_rate_limit:
                    raise GoogleRateLimitError(message, verdict=verdict) from exc
                raise GoogleRetriesExhaustedError(message, verdict=verdict) from exc

            wait = _next_wait(attempt, verdict)
            if wait > max_wait:
                raise GoogleRateLimitError(
                    f"Rate limited on attempt {attempt}: Google asks for a "
                    f"{wait:.0f}s wait, above max_wait={max_wait:.0f}s. "
                    f"Last verdict: {verdict.reason}",
                    verdict=verdict,
                ) from exc
            if debug:
                print(f"    backing off {wait:.1f}s")
            sleep(wait)

    raise AssertionError("unreachable")  # pragma: no cover
