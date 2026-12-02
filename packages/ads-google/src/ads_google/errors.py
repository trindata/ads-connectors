"""Error classification for Google Ads API failures.

This module answers a single question: *given the exception one attempt
raised, should we retry it or give up?*

It is the base layer of the connector. It knows nothing about the retry loop
or about GAQL; it only judges. `retry.py` and `endpoints.py` depend on this,
never the other way around.

Unlike the Meta Graph API, Google Ads speaks gRPC: a failed call raises an
exception instead of returning an error body. A `GoogleAdsException` carries a
`GoogleAdsFailure` with one or more structured errors (`quota_error`,
`authentication_error`, `query_error`, ...), and those, not the gRPC status
alone, decide whether waiting can help.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import grpc
from google.ads.googleads.errors import GoogleAdsException
from google.auth import exceptions as auth_exceptions


class Outcome(Enum):
    """The two ways a failed attempt can be judged."""

    RETRYABLE = "retryable"  # transient, wait and try again
    FATAL = "fatal"          # will fail identically forever, give up now


@dataclass(frozen=True)
class Verdict:
    """The result of judging one failed attempt.

    Attributes:
        outcome: The judgment. The retry loop branches on this.
        reason: Human-readable explanation, used in logs and error messages.
        request_id: Google's request ID, when the failure carries one. It is
            what Google Ads API support asks for.
        retry_after: Seconds to wait before the next attempt. Set only on
            quota verdicts: Google's `retry_delay` when it sends one,
            otherwise DEFAULT_QUOTA_WAIT. None means "use the regular backoff".
    """

    outcome: Outcome
    reason: str
    request_id: str | None = None
    retry_after: float | None = None

    @property
    def is_rate_limit(self) -> bool:
        return self.retry_after is not None


class GoogleApiError(RuntimeError):
    """Base class for failures talking to the Google Ads API.

    Subclasses RuntimeError so existing `except RuntimeError` handlers keep
    working. The subclass tells the orchestrator what to do next.

    Attributes:
        verdict: The Verdict of the last attempt, or None when the connector
            raised the error itself.
    """

    def __init__(self, message: str, *, verdict: Verdict | None = None) -> None:
        super().__init__(message)
        self.verdict = verdict

    @property
    def retry_after(self) -> float | None:
        """Seconds Google asked us to wait, when the failure was a quota limit."""
        return self.verdict.retry_after if self.verdict else None

    @property
    def request_id(self) -> str | None:
        return self.verdict.request_id if self.verdict else None


class GoogleFatalError(GoogleApiError):
    """Retrying will fail identically: bad query, revoked token, no access.

    An orchestrator should not retry the task; a person must fix the cause.
    """


class GoogleRateLimitError(GoogleApiError):
    """Google is throttling the developer token. Retry after `retry_after` seconds.

    The daily operations quota of a Basic-access developer token also lands
    here, with a `retry_after` of hours: an orchestrator should reschedule,
    not hold a worker asleep.
    """


class GoogleRetriesExhaustedError(GoogleApiError):
    """Transient failures (internal errors, unavailable, network) outlasted
    `max_attempts`. Safe to retry the task later.
    """


# Quota errors that waiting fixes. Source: QuotaErrorEnum in the Google Ads API
# reference. ACCESS_PROHIBITED (developer token not approved) and
# EXCESSIVE_SHORT_TERM_QUERY_RESOURCE_CONSUMPTION / ..._LONG_TERM_... are not
# here: the first needs a person, the others need a lighter query.
RATE_LIMIT_ERRORS = frozenset({
    ("quota_error", "RESOURCE_EXHAUSTED"),
    ("quota_error", "RESOURCE_TEMPORARILY_EXHAUSTED"),
})

# Server-side failures Google documents as safe to retry.
TRANSIENT_ERRORS = frozenset({
    ("internal_error", "INTERNAL_ERROR"),
    ("internal_error", "TRANSIENT_ERROR"),
    ("internal_error", "DEADLINE_EXCEEDED"),
})

# gRPC statuses worth retrying when no structured failure explains them.
RETRYABLE_GRPC_CODES = frozenset({
    grpc.StatusCode.UNAVAILABLE,
    grpc.StatusCode.DEADLINE_EXCEEDED,
    grpc.StatusCode.INTERNAL,
    grpc.StatusCode.ABORTED,
})

# Wait used when Google flags a quota error but sends no retry_delay. Google's
# guidance for RESOURCE_TEMPORARILY_EXHAUSTED is to back off for about 30 s.
DEFAULT_QUOTA_WAIT = 30.0


def classify_exception(exc: BaseException) -> Verdict:
    """Judge the exception one attempt raised.

    Args:
        exc: Anything the Google Ads client raised while running a query or
            iterating its stream.

    Returns:
        A RETRYABLE or FATAL Verdict. Exceptions this module does not
        recognize are FATAL: retrying an unknown failure only hides it.
    """
    if isinstance(exc, GoogleAdsException):
        return _classify_google_ads_exception(exc)

    if isinstance(exc, auth_exceptions.RefreshError):
        # Refresh token revoked or expired, or wrong client secret.
        return Verdict(Outcome.FATAL, f"OAuth refresh failed: {exc}")

    if isinstance(exc, auth_exceptions.TransportError):
        # The token endpoint could not be reached: a network failure.
        return Verdict(Outcome.RETRYABLE, f"OAuth transport error: {exc}")

    if isinstance(exc, grpc.RpcError):
        code = _grpc_code(exc)
        detail = f"gRPC {code.name if code else 'UNKNOWN'}: {_grpc_details(exc)}"
        if code is grpc.StatusCode.RESOURCE_EXHAUSTED:
            return Verdict(Outcome.RETRYABLE, detail, retry_after=DEFAULT_QUOTA_WAIT)
        if code in RETRYABLE_GRPC_CODES:
            return Verdict(Outcome.RETRYABLE, detail)
        return Verdict(Outcome.FATAL, detail)

    return Verdict(Outcome.FATAL, f"unexpected {type(exc).__name__}: {exc}")


def _classify_google_ads_exception(exc: GoogleAdsException) -> Verdict:
    """Judge a GoogleAdsException by its structured errors.

    A failure can hold several errors. Any rate-limit error makes the whole
    attempt a rate limit; otherwise it is retryable only when *every* error is
    transient, because one fatal error fails the retry as well.
    """
    request_id = getattr(exc, "request_id", None) or None
    errors = list(getattr(getattr(exc, "failure", None), "errors", None) or [])
    detail = _describe_failure(errors, exc)

    kinds = [_error_kind(err) for err in errors]

    if any(kind in RATE_LIMIT_ERRORS for kind in kinds):
        delays = [_retry_delay(err) for err in errors]
        known = [d for d in delays if d is not None]
        wait = max(known) if known else DEFAULT_QUOTA_WAIT
        return Verdict(Outcome.RETRYABLE, f"Google Ads quota {detail}",
                       request_id=request_id, retry_after=wait)

    if kinds and all(kind in TRANSIENT_ERRORS for kind in kinds):
        return Verdict(Outcome.RETRYABLE, f"Google Ads transient error {detail}",
                       request_id=request_id)

    if not kinds:
        # No structured errors: fall back to the gRPC status.
        code = _grpc_code(getattr(exc, "error", None))
        if code in RETRYABLE_GRPC_CODES:
            return Verdict(Outcome.RETRYABLE, f"Google Ads {detail}", request_id=request_id)

    return Verdict(Outcome.FATAL, f"Google Ads error {detail}", request_id=request_id)


def _error_kind(error) -> tuple[str, str] | None:
    """(category, code) of one GoogleAdsError, e.g. ("quota_error", "RESOURCE_EXHAUSTED").

    `error_code` is a protobuf oneof: exactly one category is set, and its
    value is an enum.
    """
    error_code = getattr(error, "error_code", None)
    pb = getattr(error_code, "_pb", None)
    if pb is None:
        return None
    category = pb.WhichOneof("error_code")
    if category is None:
        return None
    value = getattr(error_code, category)
    return category, getattr(value, "name", str(value))


def _retry_delay(error) -> float | None:
    """Seconds from `details.quota_error_details.retry_delay`, if Google sent one."""
    try:
        delay = error.details.quota_error_details.retry_delay
    except AttributeError:
        return None
    seconds = delay.total_seconds() if hasattr(delay, "total_seconds") else None
    return seconds if seconds else None


def _describe_failure(errors: list, exc: GoogleAdsException) -> str:
    """Render every error of a failure, plus the request ID.

    Example output:
    "(query_error.UNRECOGNIZED_FIELD: Unrecognized field in the query:
    'campaign.nme'.) [request_id=abc123]"
    """
    parts = []
    for err in errors:
        kind = _error_kind(err)
        label = f"{kind[0]}.{kind[1]}" if kind else "unknown_error"
        message = getattr(err, "message", "") or "no message"
        field = _error_field(err)
        parts.append(f"{label}: {message}" + (f" (field {field})" if field else ""))
    if not parts:
        parts.append(_grpc_details(getattr(exc, "error", None)) or "no details")
    text = "(" + "; ".join(parts) + ")"
    request_id = getattr(exc, "request_id", None)
    if request_id:
        text += f" [request_id={request_id}]"
    return text


def _error_field(error) -> str:
    """Dotted path of the request field an error points at, if any."""
    try:
        elements = error.location.field_path_elements
    except AttributeError:
        return ""
    return ".".join(el.field_name for el in elements if getattr(el, "field_name", ""))


def _grpc_code(error) -> grpc.StatusCode | None:
    code = getattr(error, "code", None)
    if not callable(code):
        return None
    try:
        return code()
    except Exception:  # noqa: BLE001 - a broken call object must not mask the error
        return None


def _grpc_details(error) -> str:
    details = getattr(error, "details", None)
    if not callable(details):
        return str(error) if error is not None else ""
    try:
        return details() or ""
    except Exception:  # noqa: BLE001
        return ""
