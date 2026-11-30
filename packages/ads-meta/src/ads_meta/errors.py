"""Error classification for Meta Graph API responses.

This module answers a single question: *given the result of one request
attempt, should we accept it, retry it, or give up?*

It is the base layer of the connector. It knows nothing about HTTP mechanics
(retries, backoff) or about insights; it only judges. Both the retry loop
(`http.py`) and any endpoint module depend on this, never the other way around.

The central idea is that on the Meta API the HTTP status code alone is not
enough to decide whether to retry. Rate-limit errors arrive with HTTP 400 and a
specific code nested in the response body, so the body must be inspected.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum


class Outcome(Enum):
    """The three ways a request attempt can be judged."""

    SUCCESS = "success"      # got the data, stop trying
    RETRYABLE = "retryable"  # transient, wait and try again
    FATAL = "fatal"          # will fail identically forever, give up now


@dataclass(frozen=True)
class Verdict:
    """The result of judging one attempt.

    `outcome` drives control flow in the retry loop. The remaining fields carry
    context for logging and for the final error message when attempts run out.

    Attributes:
        outcome: The judgment. The retry loop branches on this.
        reason: Human-readable explanation, used in logs and error messages.
        status_code: HTTP status, when a response was actually received.
        retry_after: Seconds to wait before the next attempt. Set only on
            rate-limit verdicts: read from Meta's usage headers when they
            carry an estimate, otherwise the block time of the app's access
            tier. None means "use the regular backoff".
    """

    outcome: Outcome
    reason: str
    status_code: int | None = None
    retry_after: float | None = None


class MetaApiError(RuntimeError):
    """Base class for failures talking to the Meta API.

    Subclasses RuntimeError so existing `except RuntimeError` handlers keep
    working. The subclass tells the orchestrator what to do next; `verdict`
    carries the last judgment, when one exists.

    Attributes:
        verdict: The Verdict of the last attempt, or None (network failure,
            or an error raised by the connector itself).
    """

    def __init__(self, message: str, *, verdict: Verdict | None = None) -> None:
        super().__init__(message)
        self.verdict = verdict

    @property
    def retry_after(self) -> float | None:
        """Seconds Meta asked us to wait, when the failure was a rate limit."""
        return self.verdict.retry_after if self.verdict else None


class MetaFatalError(MetaApiError):
    """Retrying will fail identically: bad field, dead token, missing object.

    An orchestrator should not retry the task; a person must fix the cause.
    """


class MetaRateLimitError(MetaApiError):
    """Meta is throttling the app. Retry after `retry_after` seconds.

    An orchestrator should retry the task later, using `retry_after` as the
    delay instead of holding a worker asleep.
    """


class MetaRetriesExhaustedError(MetaApiError):
    """Transient failures (5xx, network) outlasted `max_attempts`.

    Safe to retry the task later.
    """


class MetaPaginationError(MetaApiError):
    """The API broke the pagination contract (a next page with no cursor).

    Raised instead of returning a silently truncated result.
    """


class MetaFieldWarning(UserWarning):
    """A requested field never appeared in any returned row.

    The Graph API can ignore an unknown or unsupported field instead of
    rejecting the request, so a typo in `fields` surfaces as an all-empty
    column. This warning makes that visible. It is a warning, not an error,
    because a valid optional field can also be absent from every row (Meta
    omits empty values, e.g. stop_time on campaigns that never stop).
    """


# Meta returns rate-limit errors with HTTP 400 and a specific code in the body.
# The status code alone cannot signal a back-off; the body must be read.
# Source: Meta Graph API error codes and rate-limiting docs. Not exhaustive for
# every API version; extend as new codes appear in production.
META_RATE_LIMIT_CODES = frozenset({4, 17, 32, 613, 80000, 80001, 80002, 80003, 80004})

# Transient server-side failures, safe to retry. Source: Meta Graph API
# error codes docs. Started with code 2 (service temporarily unavailable);
# extend as new transient codes appear in production.
# Code 1 is deliberately absent. It is ambiguous: it covers both transient
# service failures and client queries too heavy to aggregate. The heavy-query
# case cannot be fixed by retrying — only by shrinking the date window, which
# is handled upstream by _date_slicer. Classifying it as RETRYABLE would burn
# five attempts on a query that will never succeed.
META_TRANSIENT_SERVICE_CODES = frozenset({2})

# HTTP statuses worth retrying: server-side hiccups and explicit throttling.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})

# How long Meta blocks an app that reaches its rate-limit score, by Marketing
# API access tier (Meta rate-limiting docs: 300 s on development, 60 s on
# standard). Used when the response headers carry no wait estimate, which is
# the normal case on development_access: its usage headers stay at zero even
# while the block is active.
BLOCK_SECONDS_BY_TIER = {"development_access": 300.0, "standard_access": 60.0}

# Tier unknown (header missing or unrecognized): assume the strictest block.
DEFAULT_BLOCK_SECONDS = 300.0


def classify_response(response) -> Verdict:
    """Judge a completed HTTP response.

    This handles responses that *arrived*. A network failure where no response
    is received at all (a connection or read timeout) has no response object to
    inspect and is judged separately, in the retry loop's except block.

    Args:
        response: A `requests.Response`. Typed loosely to keep this module free
            of a hard import on requests; it only reads `.status_code`,
            `.headers` and `.json()`.

    Returns:
        A `Verdict` describing what to do next.
    """
    status = response.status_code

    # Happy path.
    if status == 200:
        # The Graph API can return 200 with an error nested in the body.
        try:
            body = response.json()
        except ValueError:
            return Verdict(
                Outcome.FATAL,
                "200 response with a non-JSON body (proxy or maintenance page?)",
                status_code=status,
            )

        if "error" in body:
            return _classify_body_error(body["error"], status, response)

        return Verdict(Outcome.SUCCESS, "ok", status_code=status)

    # Non-200. The body may still carry a Meta error code. This is where the
    # 400-with-rate-limit case is caught.
    try:
        body = response.json()
        if "error" in body:
            return _classify_body_error(body["error"], status, response)
    except ValueError:
        pass  # non-JSON error body; fall back to status-based judgment

    if status == 429:
        # Plain HTTP throttling, no Meta error body: wait like a rate limit.
        return Verdict(
            Outcome.RETRYABLE,
            "retryable HTTP status 429",
            status_code=status,
            retry_after=_rate_limit_wait(response),
        )

    if status in RETRYABLE_STATUSES:
        return Verdict(
            Outcome.RETRYABLE,
            f"retryable HTTP status {status}",
            status_code=status,
        )

    return Verdict(
        Outcome.FATAL,
        f"non-retryable HTTP status {status}",
        status_code=status,
    )


def _classify_body_error(error: dict, status: int, response) -> Verdict:
    """Judge a Meta error object taken from the response body.

    Args:
        error: The dict found under the "error" key of the response body.
        status: The HTTP status the error came with, carried into the Verdict.
        response: The response itself, read for rate-limit headers.

    Returns:
        RETRYABLE for known rate-limit or transient-service codes, FATAL
        for everything else.
    """
    code = error.get("code")
    detail = _describe_error(error)

    if code in META_RATE_LIMIT_CODES:
        # Meta flags rate limits with is_transient=False; the code, not that
        # flag, decides that waiting fixes the problem.
        return Verdict(
            Outcome.RETRYABLE,
            f"Meta rate limit {detail}",
            status_code=status,
            retry_after=_rate_limit_wait(response),
        )

    if code in META_TRANSIENT_SERVICE_CODES:
        return Verdict(
            Outcome.RETRYABLE,
            f"Meta transient service error {detail}",
            status_code=status,
        )

    # Any other structured error is a real problem: bad field, dead token,
    # missing object. Retrying only wastes time.
    return Verdict(
        Outcome.FATAL,
        f"Meta API error {detail}",
        status_code=status,
    )


def _describe_error(error: dict) -> str:
    """Render a Meta error object with everything needed to diagnose it.

    `message` alone is often generic ("Invalid parameter"); the cause lives in
    `error_subcode` and `error_user_msg`, and `fbtrace_id` is what Meta support
    asks for. Example output:
    "(code 100, subcode 1815001): Invalid parameter | Cannot request deleted
    objects: Deleted objects are not supported on this endpoint
    [fbtrace_id=AcDw...]"
    """
    code = error.get("code")
    subcode = error.get("error_subcode")
    head = f"(code {code}, subcode {subcode})" if subcode else f"(code {code})"
    text = f"{head}: {error.get('message', 'no message')}"

    title, user_msg = error.get("error_user_title"), error.get("error_user_msg")
    if title or user_msg:
        text += " | " + ": ".join(part for part in (title, user_msg) if part)

    trace = error.get("fbtrace_id")
    if trace:
        text += f" [fbtrace_id={trace}]"
    return text


def _rate_limit_wait(response) -> float:
    """Seconds to wait after a rate-limit refusal.

    Meta sends no Retry-After header. It reports throttle state in JSON
    headers instead:

    - X-Business-Use-Case-Usage: `estimated_time_to_regain_access`, in MINUTES.
    - X-Ad-Account-Usage: `reset_time_duration`, in SECONDS, plus the app's
      `ads_api_access_tier`.

    The largest estimate wins. With no estimate (zeros or missing headers),
    falls back to the block time of the app's access tier.

    Args:
        response: Object with a `.headers` mapping. `requests` headers are
            case-insensitive; a plain dict must use lowercase names.

    Returns:
        Seconds to wait. Always positive.
    """
    headers = getattr(response, "headers", None) or {}
    waits: list[float] = []

    usage_by_business = _parse_json_header(headers, "x-business-use-case-usage")
    if usage_by_business:
        for usages in usage_by_business.values():
            if not isinstance(usages, list):
                continue
            for usage in usages:
                if not isinstance(usage, dict):
                    continue
                minutes = usage.get("estimated_time_to_regain_access")
                if minutes:
                    waits.append(float(minutes) * 60)

    account = _parse_json_header(headers, "x-ad-account-usage")
    if account and account.get("reset_time_duration"):
        waits.append(float(account["reset_time_duration"]))

    if waits:
        return max(waits)

    tier = account.get("ads_api_access_tier") if account else None
    return BLOCK_SECONDS_BY_TIER.get(tier, DEFAULT_BLOCK_SECONDS)


def _parse_json_header(headers, name: str) -> dict | None:
    """Parse a JSON-valued header into a dict; None if absent or malformed."""
    raw = headers.get(name)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
