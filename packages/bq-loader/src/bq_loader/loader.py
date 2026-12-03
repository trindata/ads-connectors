"""Load DataFrames into BigQuery and read results back.

Three ways to write, all with an explicit schema:

- `load_dataframe(..., mode="truncate")`: the table becomes the DataFrame.
- `load_dataframe(..., mode="append")`: the rows are added.
- `replace_window(...)`: the rows of a date window are swapped for the
  DataFrame in one transaction. Either the old rows are gone and the new ones
  are in, or nothing changed. This is the incremental load.

Dependency direction: loader -> table -> errors.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pandas as pd
from google.api_core import exceptions as gexc
from google.cloud import bigquery
from google.oauth2 import service_account

from .errors import DataFrameValidationError
from .table import (
    BigQueryTable,
    SchemaLike,
    as_table,
    check_column_name,
    normalize_schema,
    validate_dataframe,
)

WriteMode = Literal["truncate", "append", "empty"]

_WRITE_DISPOSITIONS = {
    "truncate": bigquery.WriteDisposition.WRITE_TRUNCATE,
    "append": bigquery.WriteDisposition.WRITE_APPEND,
    "empty": bigquery.WriteDisposition.WRITE_EMPTY,  # fails if the table has rows
}

# Column types replace_window can delete by, and how each becomes a DATE.
# TIMESTAMP is cut at the UTC day, the same day the DataFrame check uses.
_WINDOW_TYPES = {"DATE": "{col}", "DATETIME": "DATE({col})", "TIMESTAMP": "DATE({col})"}

# A staging table left behind by a crashed process disappears on its own.
STAGING_TTL = timedelta(hours=6)


@dataclass(frozen=True)
class LoadResult:
    """What one write did."""

    table: str
    rows: int
    job_id: str | None = None


# ==============================================================================
# Client
# ==============================================================================


def create_client(project_id: str | None = None, *,
                  location: str | None = "US",
                  credentials_path: str | Path | None = None) -> bigquery.Client:
    """Build a BigQuery client.

    Args:
        project_id: Project that runs (and is billed for) the jobs. Defaults
            to the service account's project, or the ADC project.
        location: Where the datasets live ("US", "EU", "southamerica-east1").
        credentials_path: A service-account JSON file. When omitted, Google's
            Application Default Credentials are used: the file named by
            GOOGLE_APPLICATION_CREDENTIALS, or `gcloud auth application-default
            login` on a development machine.
    """
    credentials = None
    if credentials_path is not None:
        path = Path(credentials_path)
        if not path.is_file():
            raise FileNotFoundError(f"BigQuery credentials not found: {path}")
        credentials = service_account.Credentials.from_service_account_file(str(path))
        project_id = project_id or credentials.project_id
    return bigquery.Client(project=project_id, credentials=credentials, location=location)


def load_client_from_env() -> bigquery.Client:
    """Client configured by environment variables.

    GOOGLE_APPLICATION_CREDENTIALS  service-account JSON path (or ADC from gcloud)
    BQ_PROJECT_ID                   optional, defaults to the credentials' project
    BQ_LOCATION                     optional, defaults to "US"
    """
    return create_client(os.environ.get("BQ_PROJECT_ID") or None,
                         location=os.environ.get("BQ_LOCATION") or "US")


# ==============================================================================
# Write
# ==============================================================================


def load_dataframe(client: bigquery.Client,
                   df: pd.DataFrame,
                   table: BigQueryTable | str,
                   schema: SchemaLike,
                   *,
                   mode: WriteMode = "truncate") -> LoadResult:
    """Write the DataFrame to the table in one load job.

    The table is created with `schema` when it does not exist. An empty
    DataFrame raises instead of truncating the table.
    """
    if mode not in _WRITE_DISPOSITIONS:
        raise ValueError(f"mode must be one of {sorted(_WRITE_DISPOSITIONS)}, got {mode!r}")
    target = as_table(table)
    fields = normalize_schema(schema)
    df = validate_dataframe(df, fields)

    job_config = bigquery.LoadJobConfig(schema=fields,
                                        write_disposition=_WRITE_DISPOSITIONS[mode])
    job = client.load_table_from_dataframe(df, target.full_table_id, job_config=job_config)
    job.result()
    return LoadResult(target.full_table_id, len(df), getattr(job, "job_id", None))


def replace_window(client: bigquery.Client,
                   df: pd.DataFrame,
                   table: BigQueryTable | str,
                   schema: SchemaLike,
                   *,
                   date_column: str,
                   start: date | str,
                   end: date | str) -> LoadResult:
    """Replace the rows whose `date_column` falls in [start, end] with `df`.

    Steps: load `df` into a staging table next to the target, then in one
    transaction delete the window from the target and insert the staging
    rows; the staging table is dropped at the end. A failure at any step
    leaves the target as it was.

    Every row of `df` must fall inside the window (and none may have an empty
    date): a row outside it would never be deleted by the next run and would
    turn into a duplicate. The target is created with `schema` on first use.
    """
    target = as_table(table)
    fields = normalize_schema(schema)
    df = validate_dataframe(df, fields)
    start_d, end_d = _as_date(start, "start"), _as_date(end, "end")
    if start_d > end_d:
        raise ValueError(f"start {start_d} is after end {end_d}")

    check_column_name(date_column)
    by_name = {f.name: f for f in fields}
    if date_column not in by_name:
        raise ValueError(f"date_column {date_column!r} is not in the schema")
    field_type = by_name[date_column].field_type.upper()
    if field_type not in _WINDOW_TYPES:
        raise ValueError(f"date_column {date_column!r} is {field_type}; "
                         f"expected one of {sorted(_WINDOW_TYPES)}")
    _check_rows_in_window(df[date_column], date_column, start_d, end_d)

    client.create_table(bigquery.Table(target.full_table_id, schema=fields), exists_ok=True)

    staging = BigQueryTable(target.project_id, target.dataset,
                            f"_bq_loader_staging_{target.table}_{uuid.uuid4().hex[:12]}")
    staging_table = bigquery.Table(staging.full_table_id, schema=fields)
    staging_table.expires = datetime.now(UTC) + STAGING_TTL
    client.create_table(staging_table)
    try:
        load_job = client.load_table_from_dataframe(
            df, staging.full_table_id,
            job_config=bigquery.LoadJobConfig(
                schema=fields, write_disposition=bigquery.WriteDisposition.WRITE_APPEND))
        load_job.result()

        script = _replace_window_script(target, staging, [f.name for f in fields],
                                        _WINDOW_TYPES[field_type].format(col=f"`{date_column}`"),
                                        start_d, end_d)
        job = client.query(script)
        job.result()
    finally:
        client.delete_table(staging.full_table_id, not_found_ok=True)

    return LoadResult(target.full_table_id, len(df), getattr(job, "job_id", None))


def _replace_window_script(target: BigQueryTable, staging: BigQueryTable,
                           columns: list[str], date_expr: str,
                           start: date, end: date) -> str:
    # Dates are inlined from validated date objects; identifiers were
    # validated by BigQueryTable and check_column_name.
    cols = ", ".join(f"`{c}`" for c in columns)
    return f"""
BEGIN
  BEGIN TRANSACTION;
  DELETE FROM {target.sql}
  WHERE {date_expr} BETWEEN DATE '{start.isoformat()}' AND DATE '{end.isoformat()}';
  INSERT INTO {target.sql} ({cols})
  SELECT {cols} FROM {staging.sql};
  COMMIT TRANSACTION;
EXCEPTION WHEN ERROR THEN
  ROLLBACK TRANSACTION;
  RAISE USING MESSAGE = @@error.message;
END;
""".strip()


def _check_rows_in_window(values: pd.Series, column: str, start: date, end: date) -> None:
    try:
        stamps = pd.to_datetime(values)
    except (ValueError, TypeError) as exc:
        raise DataFrameValidationError(f"Column {column!r} has values that are not dates") \
            from exc
    if stamps.dt.tz is not None:
        stamps = stamps.dt.tz_convert("UTC")
    if stamps.isna().any():
        raise DataFrameValidationError(
            f"Column {column!r} has {int(stamps.isna().sum())} empty dates; "
            "rows without a date cannot belong to a window.")
    days = stamps.dt.date
    outside = days[(days < start) | (days > end)]
    if not outside.empty:
        raise DataFrameValidationError(
            f"{len(outside)} rows of {column!r} fall outside {start}..{end} "
            f"(first: {outside.iloc[0]}); they would become duplicates.")


# ==============================================================================
# Read
# ==============================================================================


def query_dataframe(client: bigquery.Client, sql: str,
                    params: Sequence[bigquery.ScalarQueryParameter] = ()) -> pd.DataFrame:
    """Run a query and return every row as a DataFrame.

    Pass values through `params` (`@name` in the SQL), never by formatting
    them into the string.
    """
    job_config = bigquery.QueryJobConfig(query_parameters=list(params)) if params else None
    return client.query(sql, job_config=job_config).result().to_dataframe()


def max_value(client: bigquery.Client, table: BigQueryTable | str, column: str) -> Any:
    """MAX(column) of the table; None when the table is empty or does not exist yet."""
    target = as_table(table)
    check_column_name(column)
    try:
        df = query_dataframe(client, f"SELECT MAX(`{column}`) AS max_value FROM {target.sql}")
    except gexc.NotFound:
        return None
    value = df["max_value"].iloc[0] if not df.empty else None
    return None if value is None or pd.isna(value) else value


def incremental_window(last_loaded: date | datetime | str | None, *,
                       lookback_days: int = 7,
                       initial_days: int = 30,
                       today: date | None = None) -> tuple[date, date]:
    """Window for the next incremental run: (start, today).

    With no previous load, the window is the last `initial_days`. Otherwise
    it reopens the last `lookback_days` before the newest loaded date, so
    late-arriving corrections (conversions, cost adjustments) are replaced.
    """
    if lookback_days < 0 or initial_days < 0:
        raise ValueError("lookback_days and initial_days must not be negative")
    today = today or date.today()
    if last_loaded is None or (not isinstance(last_loaded, str) and pd.isna(last_loaded)):
        return today - timedelta(days=initial_days), today
    start = _as_date(last_loaded, "last_loaded") - timedelta(days=lookback_days)
    return min(start, today), today


def _as_date(value: date | datetime | str, label: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError as exc:
            raise ValueError(f"{label} is not an ISO date: {value!r}") from exc
    raise TypeError(f"{label} must be a date or ISO string, got {type(value).__name__}")
