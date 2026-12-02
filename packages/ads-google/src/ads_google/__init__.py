"""Google Ads connector: retry-aware GAQL extraction through SearchStream."""

from __future__ import annotations

from .endpoints import (
    API_VERSION,
    fetch_google_entities,
    fetch_google_metrics,
    fetch_google_query,
    load_client_from_env,
)
from .errors import (
    GoogleApiError,
    GoogleFatalError,
    GoogleRateLimitError,
    GoogleRetriesExhaustedError,
    Outcome,
    Verdict,
    classify_exception,
)

__all__ = ["fetch_google_metrics",
           "fetch_google_entities",
           "fetch_google_query",
           "load_client_from_env",
           "classify_exception",
           "API_VERSION",
           "GoogleApiError",
           "GoogleFatalError",
           "GoogleRateLimitError",
           "GoogleRetriesExhaustedError",
           "Outcome",
           "Verdict"]
