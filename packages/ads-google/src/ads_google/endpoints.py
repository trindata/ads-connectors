"""Google Ads metrics and entities, read through GAQL.

This is the domain module: it builds GAQL queries, runs them through
`GoogleAdsService.SearchStream` and turns the rows into DataFrames. It owns
input validation and the raw contract, and delegates resilience to
`retry.execute_with_retry` and error judgment to `errors.classify_exception`.

Dependency direction: endpoints -> retry -> errors.
"""

from __future__ import annotations

import enum
import re
from datetime import UTC, date, datetime
from typing import Any

import pandas as pd

from .retry import execute_with_retry

# One Google Ads API version for every query. Google sunsets each version about
# a year after release, and the google-ads library only ships the latest few,
# so bump this together with the library pin in pyproject.toml, then re-run
# scripts/validate_live.py.
API_VERSION = "v26"

# ==============================================================================
# Metrics contract
# ==============================================================================

# Resource each level reads metrics from.
VALID_LEVELS = frozenset({"customer", "campaign", "ad_group", "ad_group_ad"})

DEFAULT_FIELDS_METRICS = {
    "customer": ("customer.id",
                 "metrics.cost_micros",
                 "metrics.impressions",
                 "metrics.clicks"),

    "campaign": ("campaign.id",
                 "campaign.name",
                 "metrics.cost_micros",
                 "metrics.impressions",
                 "metrics.clicks"),

    "ad_group": ("campaign.id",
                 "ad_group.id",
                 "ad_group.name",
                 "metrics.cost_micros",
                 "metrics.impressions",
                 "metrics.clicks"),

    "ad_group_ad": ("campaign.id",
                    "ad_group.id",
                    "ad_group_ad.ad.id",
                    "ad_group_ad.ad.name",
                    "metrics.cost_micros",
                    "metrics.impressions",
                    "metrics.clicks"),
}

# Always selected by fetch_google_metrics: the row's day.
DATE_FIELD = "segments.date"

# ==============================================================================
# Entities contract
# ==============================================================================

VALID_RESOURCES = frozenset({"campaign", "ad_group", "ad_group_ad"})

DEFAULT_FIELDS_ENTITIES = {
    "campaign": ("campaign.id",
                 "campaign.name",
                 "campaign.status",
                 "campaign.primary_status",
                 "campaign.serving_status",
                 "campaign.advertising_channel_type",
                 "campaign.start_date_time",
                 "campaign.end_date_time",
                 "campaign_budget.amount_micros"),

    "ad_group": ("ad_group.id",
                 "ad_group.name",
                 "ad_group.status",
                 "ad_group.type",
                 "campaign.id"),

    "ad_group_ad": ("ad_group_ad.ad.id",
                    "ad_group_ad.ad.name",
                    "ad_group_ad.status",
                    "ad_group_ad.ad.type",
                    "ad_group.id",
                    "campaign.id"),
}

# ==============================================================================
# Raw contract
# ==============================================================================

# Only lossless conversions happen here. Business rules (micros to currency,
# status translation, renames) belong to the transformation layer.
#
# - IDs (fields named `id` or ending in `_id`) become text: they are 64-bit
#   integers and a float column would round them.
# - Other integers (cost_micros, impressions, clicks, amount_micros) become
#   nullable Int64. Money stays in micros: 1_500_000 = 1.50 in account currency.
# - Doubles (conversions, ctr) stay float: that is what the API sends.
# - Enums become their names ("PAUSED"), never their numbers.
# - Date segments are parsed strictly; a malformed one stops the run.
# - Date-time fields (campaign.start_date_time) stay text: they are in the
#   account's time zone, which the value does not carry.

STRICT_DATE_COLUMNS = frozenset({"segments_date", "segments_week",
                                 "segments_month", "segments_quarter"})

# A GAQL field path: resource and field names, dot-separated.
_FIELD_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
_SELECT_RE = re.compile(r"^\s*SELECT\s+(?P<fields>.+?)\s+FROM\s", re.IGNORECASE | re.DOTALL)
_CUSTOMER_ID_RE = re.compile(r"^\d{10}$")

# ==============================================================================
# Public API
# ==============================================================================


def fetch_google_metrics(
    client,
    customer_id: str,
    *,
    since: str,
    until: str,
    level: str = "campaign",
    fields: list[str] | None = None,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    debug: bool = False,
) -> pd.DataFrame:
    """Fetch daily performance metrics for one Google Ads account.

    Builds `SELECT <fields>, segments.date FROM <level> WHERE segments.date
    BETWEEN since AND until` and runs it as one stream. No date chunking is
    needed: SearchStream returns every row of the range in one call.

    Args:
        client: A `GoogleAdsClient` with use_proto_plus=True (see
            `load_client_from_env`).
        customer_id: Account to read, 10 digits, no hyphens.
        since: First day, "YYYY-MM-DD", in the account's time zone.
        until: Last day, "YYYY-MM-DD", inclusive. Today's row is partial.
        level: Resource to read: customer, campaign, ad_group, ad_group_ad.
        fields: GAQL field paths. If None, DEFAULT_FIELDS_METRICS[level].
            `segments.date` is always added. GAQL rejects unknown fields, so
            a typo raises GoogleFatalError instead of an empty column.
        max_attempts: Attempts before giving up.
        max_wait: Longest single quota wait accepted, in seconds.
        debug: Print one line per failed attempt.

    Returns:
        One row per entity and day with data, plus `fetched_at` (UTC). Days
        with no impressions and no cost are absent: Google omits zero rows.
        Columns are the field paths with dots as underscores
        (`metrics.cost_micros` -> `metrics_cost_micros`). Empty, with those
        columns, when the range holds no data.

    Raises:
        ValueError: Invalid input, or a value that breaks the raw contract.
        GoogleApiError: The query failed definitively. The subclass says what
            to do next (GoogleFatalError, GoogleRateLimitError,
            GoogleRetriesExhaustedError). No partial result is ever returned.
    """
    if level not in VALID_LEVELS:
        raise ValueError(f"invalid level: {level!r}. Use one of: {sorted(VALID_LEVELS)}")
    since_d, until_d = _parse_day(since, "since"), _parse_day(until, "until")
    if since_d > until_d:
        raise ValueError(f"since ({since}) cannot be later than until ({until}).")

    selected = list(fields) if fields is not None else list(DEFAULT_FIELDS_METRICS[level])
    if DATE_FIELD not in selected:
        selected.append(DATE_FIELD)
    _validate_fields(selected)

    query = (
        f"SELECT {', '.join(selected)} FROM {level} "
        f"WHERE segments.date BETWEEN '{since_d.isoformat()}' AND '{until_d.isoformat()}'"
    )
    return fetch_google_query(client, customer_id, query, max_attempts=max_attempts,
                              max_wait=max_wait, debug=debug)


def fetch_google_entities(
    client,
    customer_id: str,
    resource: str,
    *,
    fields: list[str] | None = None,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    debug: bool = False,
) -> pd.DataFrame:
    """Fetch the current state of campaigns, ad groups or ads.

    A dimension snapshot, not a fact table: every call reflects the account as
    of `fetched_at`. No status filter is applied, so paused and removed
    entities come back too, as they do in the metrics history.

    Args:
        client: A `GoogleAdsClient` with use_proto_plus=True.
        customer_id: Account to read, 10 digits, no hyphens.
        resource: campaign, ad_group or ad_group_ad.
        fields: GAQL field paths. If None, DEFAULT_FIELDS_ENTITIES[resource].
        max_attempts, max_wait, debug: As in fetch_google_metrics.

    Returns:
        One row per entity, plus `fetched_at` (UTC). Empty, with the requested
        columns, when the account has none.

    Raises:
        ValueError, GoogleApiError: As in fetch_google_metrics.
    """
    if resource not in VALID_RESOURCES:
        raise ValueError(
            f"invalid resource: {resource!r}. Use one of: {sorted(VALID_RESOURCES)}"
        )
    selected = list(fields) if fields is not None else list(DEFAULT_FIELDS_ENTITIES[resource])
    _validate_fields(selected)
    query = f"SELECT {', '.join(selected)} FROM {resource}"
    return fetch_google_query(client, customer_id, query, max_attempts=max_attempts,
                              max_wait=max_wait, debug=debug)


def fetch_google_query(
    client,
    customer_id: str,
    query: str,
    *,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    debug: bool = False,
) -> pd.DataFrame:
    """Run any GAQL query and return its rows under the raw contract.

    The escape hatch for reports the two typed functions do not cover. Column
    order follows the query's SELECT list.

    Args:
        client: A `GoogleAdsClient` with use_proto_plus=True.
        customer_id: Account to read, 10 digits, no hyphens.
        query: A GAQL SELECT statement.
        max_attempts, max_wait, debug: As in fetch_google_metrics.

    Returns:
        One row per result row, plus `fetched_at` (UTC).

    Raises:
        ValueError, GoogleApiError: As in fetch_google_metrics.
    """
    _validate_customer_id(customer_id)
    if not getattr(client, "use_proto_plus", False):
        raise ValueError(
            "the GoogleAdsClient must be created with use_proto_plus=True "
            "(GOOGLE_ADS_USE_PROTO_PLUS=True); the connector reads enum names "
            "and field values the proto-plus way."
        )
    fields = _select_fields(query)
    columns = _column_names(fields)

    fetched_at = datetime.now(UTC)
    service = client.get_service("GoogleAdsService", version=API_VERSION)

    def run() -> list[list[Any]]:
        # One complete attempt: the stream is consumed to the end, so a
        # failure mid-stream discards the rows of this attempt and a retry
        # starts over instead of returning a truncated result.
        stream = service.search_stream(customer_id=customer_id, query=query)
        return [
            [_read_path(row, field) for field in fields]
            for batch in stream
            for row in batch.results
        ]

    rows = execute_with_retry(run, max_attempts=max_attempts, max_wait=max_wait,
                              debug=debug)

    df = _to_dataframe(rows, columns)
    df["fetched_at"] = fetched_at
    return df


def load_client_from_env():
    """Create a GoogleAdsClient from GOOGLE_ADS_* environment variables.

    Pins the API version this connector was validated against. Variables:
    GOOGLE_ADS_DEVELOPER_TOKEN, GOOGLE_ADS_CLIENT_ID, GOOGLE_ADS_CLIENT_SECRET,
    GOOGLE_ADS_REFRESH_TOKEN, GOOGLE_ADS_USE_PROTO_PLUS=True and, when the
    accounts are reached through a manager account (MCC),
    GOOGLE_ADS_LOGIN_CUSTOMER_ID.
    """
    from google.ads.googleads.client import GoogleAdsClient

    return GoogleAdsClient.load_from_env(version=API_VERSION)


# ==============================================================================
# Helpers
# ==============================================================================


def _validate_customer_id(customer_id: str) -> None:
    if not isinstance(customer_id, str) or not _CUSTOMER_ID_RE.match(customer_id):
        raise ValueError(
            f"customer_id must be 10 digits without hyphens (e.g. '1234567890'). "
            f"Got: {customer_id!r}"
        )


def _validate_fields(fields: list[str]) -> None:
    """Reject anything that is not a plain GAQL field path.

    Fields are interpolated into the query, so this also keeps a stray quote
    or clause out of it.
    """
    if not fields:
        raise ValueError("fields cannot be empty.")
    bad = [f for f in fields if not isinstance(f, str) or not _FIELD_RE.match(f)]
    if bad:
        raise ValueError(
            f"invalid GAQL field(s): {bad}. Use dotted paths like 'campaign.id'."
        )
    duplicated = sorted({f for f in fields if fields.count(f) > 1})
    if duplicated:
        raise ValueError(f"duplicated field(s): {duplicated}")


def _select_fields(query: str) -> list[str]:
    """Field paths of a GAQL SELECT list, in order."""
    match = _SELECT_RE.match(query)
    if not match:
        raise ValueError("query must be a GAQL statement of the form 'SELECT ... FROM ...'.")
    fields = [f.strip() for f in match.group("fields").split(",")]
    _validate_fields(fields)
    return fields


def _column_names(fields: list[str]) -> list[str]:
    columns = [f.replace(".", "_") for f in fields]
    clashes = sorted({c for c in columns if columns.count(c) > 1})
    if clashes:
        raise ValueError(f"fields map to the same column name: {clashes}")
    return columns


def _parse_day(value: str, name: str) -> date:
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a date as 'YYYY-MM-DD'. Got: {value!r}") from None


def _read_path(row, path: str) -> Any:
    """Read a dotted field path from a GoogleAdsRow and convert the value.

    Proto-plus renames fields that clash with Python names (`type` becomes
    `type_`), so both spellings are tried.
    """
    obj = row
    parts = path.split(".")
    for part in parts:
        try:
            obj = getattr(obj, part)
        except AttributeError:
            obj = getattr(obj, part + "_")
    return _convert(obj, is_id=parts[-1] == "id" or parts[-1].endswith("_id"))


def _convert(value: Any, *, is_id: bool) -> Any:
    """Turn a proto-plus value into a plain, lossless Python value."""
    if isinstance(value, enum.Enum):
        return value.name
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return str(value) if is_id else value
    if isinstance(value, (float, str)):
        return value
    if hasattr(type(value), "to_dict") and hasattr(value, "_pb"):
        # A whole message (e.g. ad_group_ad.policy_summary).
        return type(value).to_dict(value)
    try:
        return [_convert(item, is_id=is_id) for item in value]  # repeated field
    except TypeError:
        return value


def _to_dataframe(rows: list[list[Any]], columns: list[str]) -> pd.DataFrame:
    """Build the DataFrame and apply the column-level part of the raw contract.

    Raises:
        ValueError: A date segment that is not YYYY-MM-DD.
    """
    df = pd.DataFrame(rows, columns=columns)
    if df.empty:
        return df

    for col in df.columns:
        values = df[col].dropna()
        if len(values) and all(isinstance(v, int) and not isinstance(v, bool) for v in values):
            df[col] = df[col].astype("Int64")

    for col in STRICT_DATE_COLUMNS & set(df.columns):
        parsed = pd.to_datetime(df[col], format="%Y-%m-%d", errors="coerce")
        bad = parsed.isna()
        if bad.any():
            raise ValueError(
                f"{bad.sum()} value(s) in date column {col!r} are missing or not "
                f"YYYY-MM-DD. Sample: {df.loc[bad, col].head(3).tolist()}"
            )
        df[col] = parsed  # datetime64, like ads-meta's date_start

    return df
