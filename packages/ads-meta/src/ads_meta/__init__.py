"""Meta Ads connector: paginated, resilient access to the Graph API."""

from __future__ import annotations

from .endpoints import fetch_meta_entities, fetch_meta_insights
from .errors import (
    MetaApiError,
    MetaFatalError,
    MetaFieldWarning,
    MetaPaginationError,
    MetaRateLimitError,
    MetaRetriesExhaustedError,
    Outcome,
    Verdict,
    classify_response,
)
from .http import RateLimiter, configure_rate_limit

__all__ = ["fetch_meta_insights",
           "fetch_meta_entities",
           "classify_response",
           "configure_rate_limit",
           "RateLimiter",
           "MetaApiError",
           "MetaFatalError",
           "MetaRateLimitError",
           "MetaRetriesExhaustedError",
           "MetaPaginationError",
           "MetaFieldWarning",
           "Outcome",
           "Verdict"]
