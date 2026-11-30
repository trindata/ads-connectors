"""Resilient request execution: pacing, retry, backoff, and jitter.

This module knows how to run a single HTTP request *reliably*. It does not know
what it is fetching or how to build the request; the caller passes a prepared
request and this module executes it, consulting `classify_response` to decide
whether each attempt succeeded, should be retried, or is a lost cause.

Every attempt first goes through a process-wide `RateLimiter`, so requests are
spaced out across pages, windows, retries and back-to-back fetch calls alike.

Dependency direction: this imports from `errors`, never the reverse.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable

import requests

from .errors import (
    MetaFatalError,
    MetaRateLimitError,
    MetaRetriesExhaustedError,
    Outcome,
    Verdict,
    classify_response,
)

# Minimum seconds between two requests, process-wide. Sized for the Marketing
# API development tier (max score 60, decay 300 s: about one call every 5 s),
# with a margin. Lower it with configure_rate_limit() after a tier upgrade.
DEFAULT_MIN_INTERVAL = 6.0


class RateLimiter:
    """Enforces a minimum interval between the starts of consecutive requests.

    One instance is shared by every request in the process, so pacing holds
    across pagination loops, date windows, retries and separate fetch calls,
    not only inside a single loop.

    Args:
        min_interval: Minimum seconds between two request starts. 0 disables
            pacing.
        clock: Monotonic clock, injectable for tests.
    """

    def __init__(
        self,
        min_interval: float = 0.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if min_interval < 0:
            raise ValueError(f"min_interval must be >= 0. Got: {min_interval}")
        self.min_interval = min_interval
        self._clock = clock
        self._last: float | None = None
        self._lock = threading.Lock()

    def wait(self, sleep: Callable[[float], None] = time.sleep) -> None:
        """Block until `min_interval` has passed since the previous request.

        Args:
            sleep: Sleep function. The retry loop passes its own, so tests
                that inject a no-op sleep never wait for real.
        """
        with self._lock:
            if self._last is not None:
                remaining = self.min_interval - (self._clock() - self._last)
                if remaining > 0:
                    sleep(remaining)
            self._last = self._clock()


_default_limiter = RateLimiter(DEFAULT_MIN_INTERVAL)


def configure_rate_limit(min_interval: float) -> None:
    """Set the process-wide minimum interval between requests.

    Args:
        min_interval: Seconds between request starts. 0 disables pacing.
            Lower it once the app moves to a higher Marketing API tier.
    """
    if min_interval < 0:
        raise ValueError(f"min_interval must be >= 0. Got: {min_interval}")
    _default_limiter.min_interval = min_interval


def compute_backoff(
    attempt: int,
    *,
    base: float = 2.0,
    cap: float = 30.0,
    jitter: tuple[float, float] = (0.5, 1.5),
) -> float:
    """Seconds to wait before the next attempt.

    Exponential backoff with a ceiling, multiplied by random jitter. The
    ceiling keeps waits sane; the jitter breaks synchronization between
    concurrent runners that would otherwise retry in lockstep and collide
    again (the "thundering herd" problem).

    Args:
        attempt: 1-based attempt number that just failed.
        base: Exponential base. 2.0 gives 2, 4, 8, 16, ... seconds.
        cap: Maximum seconds before applying jitter.
        jitter: (low, high) multiplier range, sampled uniformly.

    Returns:
        Seconds to sleep. Always non-negative.
    """
    raw = min(base ** attempt, cap)
    return raw * random.uniform(*jitter)


def _body_preview(response, limit: int = 500) -> str:
    """First characters of a response body, for debug output."""
    text = getattr(response, "text", None)
    if text is None:
        try:
            text = str(response.json())
        except ValueError:
            text = "<unreadable body>"
    return text if len(text) <= limit else text[:limit] + "..."


def _next_wait(attempt: int, verdict: Verdict | None) -> float:
    """Seconds to wait before the next attempt, given the last verdict.

    A rate-limit verdict carries its own wait (header estimate or the tier's
    block time); retrying sooner only spends another call inside the block.
    Everything else uses the regular exponential backoff.
    """
    if verdict is not None and verdict.retry_after is not None:
        # The server's own estimate: jitter only upward, never come back early.
        return verdict.retry_after * random.uniform(1.0, 1.2)
    return compute_backoff(attempt)


def execute_with_retry(
    send: Callable[[], requests.Response],
    *,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    limiter: RateLimiter | None = None,
    debug: bool = False,
    sleep: Callable[[float], None] = time.sleep,
) -> requests.Response:
    """Run a request, retrying transient failures.

    The request itself is supplied as a zero-argument callable, so this
    function stays ignorant of URL, params, and headers. Before each attempt
    it waits on the rate limiter; then it calls `send()`, judges the result,
    and acts on the verdict:

    - SUCCESS: return the response.
    - RETRYABLE: wait and try again, unless attempts ran out. A rate limit
      waits for the time Meta asks (or the tier's block time); anything else
      uses backoff + jitter.
    - FATAL: stop immediately; retrying would fail identically.

    A network failure (no response at all) is caught here, since there is no
    response object for `classify_response` to inspect, and treated as
    retryable.

    Args:
        send: Zero-arg callable that performs one request and returns a
            Response. Typically a closure or functools.partial over
            session.get(...).
        max_attempts: Total attempts, including the first.
        max_wait: Longest single wait accepted, in seconds. A rate limit that
            asks for more fails fast instead, leaving the retry to the
            orchestrator (e.g. an Airflow task retry) rather than holding a
            worker asleep.
        limiter: Rate limiter to wait on before each attempt. If None, the
            process-wide limiter (see configure_rate_limit) is used.
        debug: Print a line per attempt; for failed attempts, also the HTTP
            status and the first characters of the response body.
        sleep: Injected sleep function, used for both pacing and retry
            waits. Defaults to time.sleep; tests pass a no-op to avoid real
            waiting.

    Returns:
        The successful Response.

    Raises:
        MetaFatalError: A FATAL verdict was reached; retrying is pointless.
        MetaRateLimitError: Still throttled when attempts ran out, or a rate
            limit asked for a wait longer than `max_wait`. `retry_after`
            carries the wait Meta asked for.
        MetaRetriesExhaustedError: Transient failures (5xx, network) lasted
            through every attempt.
        All three subclass RuntimeError and carry the last verdict.
    """
    if limiter is None:
        limiter = _default_limiter

    last_verdict: Verdict | None = None
    last_error: Exception | None = None

    for attempt in range(1, max_attempts + 1):
        limiter.wait(sleep)
        try:
            response = send()
            verdict = classify_response(response)
            last_verdict = verdict
            last_error = None  # a response arrived; supersede any prior net error

            if debug:
                print(
                    f"[attempt {attempt}/{max_attempts}] "
                    f"{verdict.outcome.value}: {verdict.reason}"
                )
                if verdict.outcome is not Outcome.SUCCESS:
                    print(f"    status {response.status_code} body: {_body_preview(response)}")

            if verdict.outcome is Outcome.SUCCESS:
                return response

            if verdict.outcome is Outcome.FATAL:
                raise MetaFatalError(
                    f"Fatal failure on attempt {attempt}: {verdict.reason}",
                    verdict=verdict,
                )

            # RETRYABLE falls through to the wait below.

        except requests.RequestException as exc:
            # No response arrived (DNS, TCP, TLS, or read timeout). Nothing for
            # classify_response to judge; treat as retryable and record it.
            last_error = exc
            last_verdict = None
            if debug:
                print(f"[attempt {attempt}/{max_attempts}] network error: {exc!r}")

        # Reached only on RETRYABLE or a caught network error.
        if attempt < max_attempts:
            wait = _next_wait(attempt, last_verdict)
            if wait > max_wait:
                reason = last_verdict.reason if last_verdict else "unknown"
                raise MetaRateLimitError(
                    f"Rate limited on attempt {attempt}: Meta asks for a "
                    f"{wait:.0f}s wait, above max_wait={max_wait:.0f}s. "
                    f"Last verdict: {reason}",
                    verdict=last_verdict,
                )
            if debug:
                print(f"    backing off {wait:.1f}s")
            sleep(wait)

    # Attempts exhausted. Report whichever cause is truthful for the *last*
    # attempt: a network error if the last attempt died on the wire, otherwise
    # the last verdict.
    if last_error is not None:
        raise MetaRetriesExhaustedError(
            f"Exhausted {max_attempts} attempts; last was a network error: {last_error!r}"
        ) from last_error

    reason = last_verdict.reason if last_verdict else "unknown"
    status = last_verdict.status_code if last_verdict else None
    message = f"Exhausted {max_attempts} attempts; last verdict: {reason} (status {status})"
    if last_verdict is not None and last_verdict.retry_after is not None:
        # Still throttled at the end: the orchestrator should wait, not just retry.
        raise MetaRateLimitError(message, verdict=last_verdict)
    raise MetaRetriesExhaustedError(message, verdict=last_verdict)
