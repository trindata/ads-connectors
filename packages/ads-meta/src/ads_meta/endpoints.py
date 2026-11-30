"""Meta Graph API insights and entities endpoints.

This is the domain module: it knows how to ask the Meta API for paid-media
insights and dimensions and turn the answer into a DataFrame. It owns input
validation and request building, and delegates all resilience (retry, backoff,
jitter) to `http.execute_with_retry`, and all error judgment to
`errors.classify_response`.

Dependency direction: data -> http -> errors.
"""

from __future__ import annotations

import functools
import json
import warnings
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pandas as pd
import requests

from .errors import MetaApiError, MetaFieldWarning, MetaPaginationError
from .http import execute_with_retry

# One Graph API version for every endpoint. Meta retires versions and features
# on a schedule (the `ids` parameter is gone from v26.0 on), so bump it here, in
# one place, and re-run the Ads Manager reconciliation after each bump.
API_VERSION = "v27.0"

# ==============================================================================
# Insights endpoint contract
# ==============================================================================

VALID_LEVELS = frozenset({"account", "campaign", "adset", "ad"})

DEFAULT_FIELDS_INSIGHTS = (
    "campaign_name", "campaign_id",
    "adset_name", "adset_id",
    "ad_name", "ad_id",
    "spend",
)

# ==============================================================================
# Entities endpoint contract
# ==============================================================================

# Defaults differ per edge: a field valid on one level is rejected on another
# (daily_budget does not exist on ads), so a single shared default cannot work.
DEFAULT_FIELDS_BY_EDGE = {
    "campaigns": ("id", "name", "effective_status", "objective",
                  "daily_budget", "lifetime_budget", "budget_remaining",
                  "start_time", "stop_time", "updated_time"),
    "adsets": ("id", "name", "campaign_id", "effective_status",
               "daily_budget", "lifetime_budget", "budget_remaining",
               "start_time", "end_time", "updated_time"),
    "ads": ("id", "name", "adset_id", "campaign_id",
            "effective_status", "updated_time"),
}

# Statuses accepted by each list edge's effective_status filter.
# DELETED is excluded everywhere: list edges reject it (code 100, subcode 1815001).
# The filter is an allowlist: any status it does not name is dropped silently.
# Missing ADSET_PAUSED once hid ~45% of ad spend from the ads snapshot.
# Tuples, not sets: values are serialized into the query string in this order,
# which keeps requests reproducible across runs.
STATUSES_BY_EDGE = {
    "campaigns": ("ACTIVE", "PAUSED", "ARCHIVED", "IN_PROCESS", "WITH_ISSUES"),
    "adsets": ("ACTIVE", "PAUSED", "ARCHIVED", "CAMPAIGN_PAUSED",
               "IN_PROCESS", "WITH_ISSUES"),
    "ads": ("ACTIVE", "PAUSED", "ARCHIVED", "CAMPAIGN_PAUSED", "ADSET_PAUSED",
            "PENDING_REVIEW", "DISAPPROVED", "PREAPPROVED", "PENDING_BILLING_INFO",
            "IN_PROCESS", "WITH_ISSUES"),
}

VALID_EDGES = frozenset({"campaigns", "adsets", "ads"})

# Fields Meta legitimately omits from every row when no object uses them (no
# campaign with a lifetime budget, no ad set with an end date). They are left
# out of the missing-field warning so it only fires on real typos; a warning
# that shows up on every run gets ignored.
OPTIONAL_FIELDS = frozenset({"daily_budget", "lifetime_budget", "budget_remaining",
                             "stop_time", "end_time"})

# ==============================================================================
# Column sets for type coercion
# ==============================================================================

# Raw contract: the connector only makes lossless conversions that protect the
# contract (and fails loud when a value breaks it). Business rules (currency
# units, effective budget, label translation) belong to the dbt staging layer.
# IDs are never converted: Meta IDs are 64-bit integers that lose precision as
# floats, so they stay strings.

# Money metrics: exact decimals (BigQuery NUMERIC). Floats accumulate rounding
# error when large amounts of money are summed.
MONEY_COLUMNS = frozenset({"spend"})

# Count metrics: integers (BigQuery INT64).
COUNT_COLUMNS = frozenset({"impressions", "clicks", "reach"})

# Insights row dates. date_start is the column the loader deletes and inserts
# by, so a value that fails to parse must stop the run: as NaT the row would
# fall outside every load window and vanish without an error.
WINDOW_DATE_COLUMNS = frozenset({"date_start", "date_stop"})

# Entity timestamps, sent with a UTC offset (e.g. "2026-08-04T10:00:00-0300").
# Parsed to UTC: offsets can differ row to row (daylight saving, account
# changes), and mixed offsets cannot share one naive column.
TIMESTAMP_COLUMNS = frozenset({"start_time", "stop_time", "end_time", "updated_time"})

# Budgets, kept exactly as the API sends them: integers in the account
# currency's minor unit (cents for BRL). Converting to currency units depends on
# the account currency, so it happens in staging, not here (BigQuery INT64).
MINOR_UNIT_COLUMNS = frozenset({"daily_budget", "lifetime_budget", "budget_remaining"})

# ==============================================================================
# Public APIs
# ==============================================================================


def fetch_meta_entities(
    access_token: str,
    ad_account_id: str,
    edge: str,
    *,
    fields: list[str] | None = None,
    limit: int = 500,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    timeout: tuple[float, float] = (5.0, 120.0),
    session: requests.Session | None = None,
    debug: bool = False,
    api_version: str = API_VERSION,
    status_inclusion: list[str] | None = None,
) -> pd.DataFrame:
    """Fetch entity metadata (dimensions) from a Meta ad account edge.

    Returns the current state of campaigns, ad sets or ads: names, statuses,
    budgets and schedule. Unlike insights, this is a dimension snapshot, not
    a historical fact table — every call reflects the account as of
    `fetched_at`, with no time dimension of its own.

    All pages of the collection are walked through the results cursor, and
    every page request is retried on transient failures.

    Args:
        access_token: Meta access token. Sent via the Authorization header.
        ad_account_id: Account ID, with the act_ prefix (e.g. "act_123456").
        edge: Collection to fetch. One of: campaigns, adsets, ads. Note the
            plural: these are Graph API edges, unlike the singular `level`
            values used by fetch_meta_insights.
        fields: Fields to collect. If None, DEFAULT_FIELDS_BY_EDGE[edge] is
            used. Not validated locally. Depending on the field, Meta either
            rejects an unknown or unsupported field (error code 100) or
            ignores it; a field that never comes back in any row raises a
            MetaFieldWarning, since it would otherwise be an all-empty column.
        limit: Records per page (internal pagination; does not cap the total).
        max_attempts: Attempts per page request before giving up.
        max_wait: Longest single rate-limit wait accepted, in seconds. A
            longer one raises MetaRateLimitError at once, leaving the retry to
            the orchestrator instead of holding the process asleep.
        timeout: (connect, read) tuple, in seconds.
        session: Session to reuse across all pages. If None, one is created
            and closed at the end.
        debug: Print one line per request attempt; for failed attempts, also
            the HTTP status and the start of the response body.
        api_version: Graph API version.
        status_inclusion: Statuses to include. If None, STATUSES_BY_EDGE[edge]
            is used. Must be a subset of that tuple. Without an explicit
            filter the API hides archived objects. Deleted objects are never
            returned by list edges; their history survives only in insights.

    Returns:
        A DataFrame with one row per entity, plus a `fetched_at` column
        holding the UTC timestamp of the call. Empty (but with the requested
        columns) if the collection holds no data.

    Raises:
        ValueError: Invalid input (account without act_, unknown edge,
            status not valid for the edge), or a budget value that could not
            be parsed as numeric.
        MetaApiError: A page request failed definitively. The subclass says
            what to do next (MetaFatalError, MetaRateLimitError,
            MetaRetriesExhaustedError, MetaPaginationError; all subclass
            RuntimeError). The message names the failed page and how many
            rows had arrived. Rows fetched before the failure are discarded;
            the function does not return a partial result.

    Note:
        `effective_status` is both a request filter and a response field, so
        it may appear twice in the query string with different meanings.

    Note:
        Budget columns keep the API's unit: integers in the account
        currency's minor unit (5000 = R$ 50,00 for BRL). Converting to
        currency units is a staging rule, because it depends on the account
        currency.

    Note:
        `fetched_at` is derived locally, not requested from the API. Passing
        it in `fields` would produce a Meta error code 100.
    """
    # --- Layer 1: validate at the border, before spending a request. ---
    if not ad_account_id.startswith("act_"):
        raise ValueError(
            f"ad_account_id must start with 'act_'. Got: {ad_account_id!r}"
        )

    if edge not in VALID_EDGES:
        raise ValueError(
            f"invalid edge: {edge!r}. Use one of: {sorted(VALID_EDGES)}"
        )

    if fields is not None:
        selected_fields = list(fields)
    else:
        selected_fields = list(DEFAULT_FIELDS_BY_EDGE[edge])

    edge_statuses = STATUSES_BY_EDGE[edge]
    if status_inclusion is not None:
        selected_statuses = list(status_inclusion)
    else:
        selected_statuses = list(edge_statuses)

    invalid = set(selected_statuses) - set(edge_statuses)
    if invalid:
        raise ValueError(
            f"invalid status(es) for {edge!r}: {sorted(invalid)}. "
            f"Use one of: {sorted(edge_statuses)}"
        )

    # Read the clock once: every row of this snapshot carries the same stamp.
    fetched_at = datetime.now(UTC)

    # --- Layer 2: build the request skeleton. ---
    url = f"https://graph.facebook.com/{api_version}/{ad_account_id}/{edge}"
    headers = {"Authorization": f"Bearer {access_token}"}
    base_params: dict[str, str | int] = {
        "fields": ",".join(selected_fields),
        "limit": limit,
        # Filter, not a field: without it the API hides archived objects.
        "effective_status": json.dumps(selected_statuses, separators=(",", ":"))
    }

    # --- Layer 3: fetch results. ---
    owns_session = session is None
    sess = session or requests.Session()
    try:
        rows = _paginate_result(
            sess,
            url,
            base_params,
            headers,
            max_attempts=max_attempts,
            max_wait=max_wait,
            timeout=timeout,
            debug=debug,
        )
    finally:
        if owns_session:
            sess.close()

    _warn_missing_fields(rows, selected_fields, edge)
    df = _to_dataframe(rows, selected_fields)
    df["fetched_at"] = fetched_at
    return df


def fetch_meta_insights(
    access_token: str,
    ad_account_id: str,
    *,
    fields: list[str] | None = None,
    level: str = "ad",
    time_increment: int | None | str = 1,
    since: str,
    until: str,
    limit: int = 1000,
    max_attempts: int = 5,
    max_wait: float = 900.0,
    timeout: tuple[float, float] = (5.0, 120.0),
    session: requests.Session | None = None,
    debug: bool = False,
    api_version: str = API_VERSION,
    day_chunks: int = 90,
) -> pd.DataFrame:
    """Fetch paid-media insights from the Meta Graph API, with pagination
    and automatic date-window chunking.

    Collects performance metrics at the requested level (account, campaign,
    adset or ad). The [since, until] range is split into chunk windows
    via _date_slicer to avoid Meta's server-side aggregation timeout on
    large ranges at daily granularity; each window is then paginated
    through its results cursor, and every page request is retried on
    transient failures.

    Args:
        access_token: Meta access token. Sent via the Authorization header.
        ad_account_id: Account ID, with the act_ prefix (e.g. "act_123456").
        fields: Fields to collect. If None, DEFAULT_FIELDS_INSIGHTS is used.
            A field that never comes back in any row raises a
            MetaFieldWarning (a typo would otherwise be an all-empty column).
        level: Granularity. One of: account, campaign, adset, ad.
        time_increment: Days per row (int, e.g. 1 for daily rows). None or
            a string value (e.g. "monthly", "all_days") also disables
            chunking, since only integer daily granularity is documented
            to trigger the aggregation timeout.
        since: Window start, "YYYY-MM-DD".
        until: Window end, "YYYY-MM-DD".
        limit: Records per page (internal pagination; does not cap the total).
        max_attempts: Attempts per page request before giving up.
        max_wait: Longest single rate-limit wait accepted, in seconds. A
            longer one raises MetaRateLimitError at once, leaving the retry to
            the orchestrator instead of holding the process asleep.
        timeout: (connect, read) tuple, in seconds.
        session: Session to reuse across all windows and pages. If None,
            one is created and closed at the end.
        debug: Print one line per request attempt; for failed attempts, also
            the HTTP status and the start of the response body.
        api_version: Graph API version.
        day_chunks: Both the threshold to trigger chunking and the size of
            each resulting window, in days.

    Returns:
        A DataFrame with one row per entity and period, covering the full
        since/until range across all chunks, plus a `fetched_at` column
        holding the UTC timestamp of the call. Empty (but with the requested
        columns) if no window holds data.

    Raises:
        ValueError: Invalid input (account without act_, invalid level,
            reversed dates), a metric value that could not be parsed as
            numeric, or a date_start/date_stop that is missing or malformed.
        MetaApiError: A page request failed definitively, in any window. The
            subclass says what to do next (MetaFatalError, MetaRateLimitError,
            MetaRetriesExhaustedError, MetaPaginationError; all subclass
            RuntimeError). The message names the failed page and how many
            rows of that window had arrived. Rows from windows fetched before
            the failure are discarded; the function does not return a
            partial result.

    Note:
        `fetched_at` is derived locally, not requested from the API. Passing
        it in `fields` would produce a Meta error code 100.
    """
    # --- Layer 1: validate at the border, before spending a request. ---
    if not ad_account_id.startswith("act_"):
        raise ValueError(
            f"ad_account_id must start with 'act_'. Got: {ad_account_id!r}"
        )
    if level not in VALID_LEVELS:
        raise ValueError(
            f"invalid level: {level!r}. Use one of: {sorted(VALID_LEVELS)}"
        )
    if since > until:
        raise ValueError(f"since ({since}) cannot be later than until ({until}).")

    if fields is not None:
        selected_fields = list(fields)
    else:
        selected_fields = list(DEFAULT_FIELDS_INSIGHTS)

    # Read the clock once: every row of this extraction carries the same stamp.
    fetched_at = datetime.now(UTC)

    # --- Layer 2: build the request skeleton. ---
    url = f"https://graph.facebook.com/{api_version}/{ad_account_id}/insights"
    headers = {"Authorization": f"Bearer {access_token}"}
    base_params: dict[str, str | int] = {
        "fields": ",".join(selected_fields),
        "level": level,
        "limit": limit,
    }
    if time_increment is not None:
        base_params["time_increment"] = time_increment

    windows = _date_slicer(time_increment, since, until, day_chunks=day_chunks)

    # --- Layer 3: fetch each window, reusing one session throughout. ---
    owns_session = session is None
    sess = session or requests.Session()
    try:
        rows: list[dict] = []
        for window_since, window_until in windows:
            time_range = json.dumps(
                {"since": window_since, "until": window_until},
                separators=(",", ":"),
            )
            params = dict(base_params)
            params["time_range"] = time_range

            rows.extend(
                _paginate_result(
                    sess,
                    url,
                    params,
                    headers,
                    max_attempts=max_attempts,
                    max_wait=max_wait,
                    timeout=timeout,
                    debug=debug,
                )
            )
    finally:
        if owns_session:
            sess.close()

    # Meta always returns date_start/date_stop regardless of `fields`. They are
    # appended here so _to_dataframe's column filter doesn't drop the row's time
    # granularity; the comprehension avoids duplicating them when the caller
    # already asked for them explicitly.
    columns = selected_fields + [
        c for c in ("date_start", "date_stop") if c not in selected_fields
    ]

    _warn_missing_fields(rows, selected_fields, "insights")
    df = _to_dataframe(rows, columns)
    df["fetched_at"] = fetched_at
    return df


# ==============================================================================
# Helper functions
# ==============================================================================


def _paginate_result(
    sess: requests.Session,
    url: str,
    params: dict[str, str | int],
    headers: dict[str, str],
    *,
    max_attempts: int,
    max_wait: float = 900.0,
    timeout: tuple[float, float],
    debug: bool,
) -> list[dict]:
    """Fetch every page of a Graph API collection, following the cursor.

    Serves both the insights and the entity endpoints: it only knows how to
    walk `data` + `paging`, not what the rows mean. Resilience is delegated
    to execute_with_retry per page.

    Args:
        sess: Session used for every page request. Not opened or closed
            here; lifecycle is owned by the caller.
        url: Full endpoint URL, node and edge already resolved.
        params: Query params shared by every page. Copied before each
            request and extended with the pagination cursor from page two on.
        headers: Request headers, including the Authorization bearer token.
        max_attempts: Attempts per page request before giving up.
        max_wait: Longest single rate-limit wait accepted, in seconds. A
            longer one raises MetaRateLimitError at once, leaving the retry to
            the orchestrator instead of holding the process asleep.
        timeout: (connect, read) tuple, in seconds.
        debug: Print one line per request attempt; for failed attempts, also
            the HTTP status and the start of the response body.

    Returns:
        Every row dict returned across all pages, in the order received.
        Empty list if the collection holds no data.

    Raises:
        MetaApiError: A page request failed definitively. Re-raised as the
            same subclass, with the page number and how many rows had arrived
            before it added to the message.
        MetaPaginationError: The API announced a next page without a cursor
            to reach it. Raised instead of returning a truncated result.

    Note:
        Pagination stops on the absence of `paging.next`, the canonical
        signal. `cursors.after` is not a reliable stop condition: Meta may
        echo a cursor on the last page.
    """
    rows: list[dict] = []
    after: str | None = None
    page = 0

    while True:
        page += 1
        page_params = dict(params)
        if after:
            page_params["after"] = after

        send = functools.partial(
            sess.get, url, params=page_params, headers=headers, timeout=timeout
        )
        try:
            response = execute_with_retry(
                send, max_attempts=max_attempts, max_wait=max_wait, debug=debug
            )
        except MetaApiError as exc:
            # Say where it stopped: without this, a failure on page 12 of 13
            # looks the same as one on page 1. Same subclass, so the caller
            # still knows whether to retry.
            raise type(exc)(
                f"Page {page} failed after {len(rows)} rows had arrived "
                f"({url}): {exc}",
                verdict=exc.verdict,
            ) from exc

        body = response.json()
        rows.extend(body.get("data", []))

        paging = body.get("paging", {})
        if "next" not in paging:
            break
        after = paging.get("cursors", {}).get("after")
        if not after:
            # A next page exists but there is no cursor to reach it. Stopping
            # here would return a partial result that looks complete.
            raise MetaPaginationError(
                f"Page {page} announces a next page but carries no cursor; "
                f"{len(rows)} rows had arrived ({url})."
            )

    return rows


def _warn_missing_fields(rows: list[dict], fields: list[str], source: str) -> None:
    """Warn about requested fields that no returned row carries.

    Meta may silently ignore an unknown field instead of failing, and it omits
    empty optional values, so the only observable symptom of a typo is a
    field that never shows up. With no rows there is nothing to judge.
    Fields in OPTIONAL_FIELDS are skipped: Meta omits them whenever no
    object uses them.
    """
    if not rows:
        return
    seen: set[str] = set()
    for row in rows:
        seen.update(row)
    missing = [f for f in fields if f not in seen and f not in OPTIONAL_FIELDS]
    if missing:
        warnings.warn(
            f"{source}: requested field(s) {missing} never came back in "
            f"{len(rows)} row(s). A typo or a field this endpoint does not "
            f"support ends up as an all-empty column, not as an error.",
            MetaFieldWarning,
            stacklevel=3,
        )


def _date_slicer(
    time_increment: int | None | str,
    since: str,
    until: str,
    day_chunks: int = 90,
) -> list[tuple[str, str]]:
    """Split a date range into chunks to avoid Meta's aggregation timeout.

    Large ranges at daily granularity (time_increment=1) trigger Meta's
    generic error code 1. Skipped when time_increment is not an int (i.e.
    None, or a string value like "monthly"/"all_days"), since only integer
    daily granularity is documented to cause the timeout; those queries'
    cost doesn't grow with range length the same way.

    Args:
        time_increment: Days per row (int) to check for chunking. Any
            non-int value (None or str) skips chunking.
        since: Range start, ISO format ("YYYY-MM-DD").
        until: Range end, ISO format ("YYYY-MM-DD"), inclusive.
        day_chunks: Both the threshold to trigger chunking and the size of each
            resulting window, in days. Ranges longer than this many days
            (both ends counted) are split.

    Returns:
        Contiguous, non-overlapping (since, until) pairs covering the
        full range in order. A single unchanged pair if chunking isn't needed.

    Note:
        The date window threshold is an empirical safety margin, not a
        documented Meta limit — the exact boundary is unmeasured.
    """
    since_dt = date.fromisoformat(since)
    until_dt = date.fromisoformat(until)
    delta = until_dt - since_dt

    # delta.days is until - since; the range holds one day more (both ends).
    if not isinstance(time_increment, int) or delta.days + 1 <= day_chunks:
        return [(since, until)]

    chunks: list[tuple[str, str]] = []
    for offset in range(0, delta.days + 1, day_chunks):
        chunk_start = since_dt + timedelta(days=offset)
        chunk_end = min(chunk_start + timedelta(days=day_chunks - 1), until_dt)
        chunks.append((chunk_start.isoformat(), chunk_end.isoformat()))
        if chunk_end == until_dt:
            break

    return chunks


def _to_dataframe(
    rows: list[dict],
    columns: list[str] | None = None,
) -> pd.DataFrame:
    """Convert accumulated row dicts into a typed DataFrame.

    Applies the raw contract: only lossless conversions that protect it.
    Columns are converted only when present (fields is configurable).
    Numeric checks count failures instead of swallowing them, so a silent
    format change in the API surfaces instead of corrupting downstream
    metrics.

    Args:
        rows: Row dicts as returned by the API, already accumulated across
            pages and windows.
        columns: Columns the resulting DataFrame should hold. When rows are
            present this both filters and orders them, so a key the API
            returned but the caller didn't ask for is dropped. When rows are
            empty it preserves the schema, which would otherwise be lost.

    Returns:
        A DataFrame with the requested columns: money metrics as exact
        Decimal, counts and budgets as nullable integers (Int64), window
        dates as dates, entity timestamps in UTC. Budgets stay in the API's
        minor unit; no business conversion happens here.

    Raises:
        ValueError: A metric or budget value that is not a number (or, for
            counts and budgets, not an integer), or a window date
            (date_start/date_stop) that is missing or malformed.

    Note:
        Entity timestamps use errors="coerce" (bad values become NaT) while
        metrics and window dates raise. The asymmetry is deliberate: a
        malformed timestamp degrades a row; a malformed metric corrupts an
        aggregate, and a malformed window date drops the row from the load.
    """
    df = pd.DataFrame(rows, columns=columns)
    if df.empty:
        return df

    for col in MONEY_COLUMNS & set(df.columns):
        _check_numeric(df, col)
        # Built from the API's text, not from a float, so "12.50" stays exact.
        df[col] = df[col].map(lambda v: Decimal(str(v)) if pd.notna(v) else None)

    for col in (COUNT_COLUMNS | MINOR_UNIT_COLUMNS) & set(df.columns):
        coerced = _check_numeric(df, col)
        fractional = coerced.notna() & (coerced % 1 != 0)
        if fractional.any():
            raise ValueError(
                f"{fractional.sum()} value(s) in column {col!r} are not integers. "
                f"Sample: {df.loc[fractional, col].head(3).tolist()}"
            )
        df[col] = coerced.astype("Int64")

    for col in WINDOW_DATE_COLUMNS & set(df.columns):
        parsed = pd.to_datetime(df[col], format="%Y-%m-%d", errors="coerce")
        bad = parsed.isna()
        if bad.any():
            raise ValueError(
                f"{bad.sum()} value(s) in window column {col!r} are missing or "
                f"not YYYY-MM-DD. Sample: {df.loc[bad, col].head(3).tolist()}"
            )
        df[col] = parsed

    for col in TIMESTAMP_COLUMNS & set(df.columns):
        df[col] = pd.to_datetime(df[col], errors="coerce", utc=True)

    return df


def _check_numeric(df: pd.DataFrame, col: str) -> pd.Series:
    """Parse a column as numbers, failing loud on any value that is not one.

    Fail-fast by design: a few bad rows in spend silently becoming NaN would
    corrupt ROAS downstream. Missing values stay missing.

    Returns:
        The column parsed as floats, for further checks. The caller decides
        the final type.
    """
    coerced = pd.to_numeric(df[col], errors="coerce")
    failed = coerced.isna() & df[col].notna()
    if failed.any():
        raise ValueError(
            f"{failed.sum()} value(s) in column {col!r} could not be parsed "
            f"as numeric. Sample: {df.loc[failed, col].head(3).tolist()}"
        )
    return coerced
