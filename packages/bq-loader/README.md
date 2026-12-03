# bq-loader

BigQuery sink: writes DataFrames with an explicit schema, and replaces date
windows in one transaction for incremental loads.

```python
from bq_loader import (incremental_window, load_client_from_env, load_dataframe,
                       max_value, query_dataframe, replace_window)

client = load_client_from_env()      # GOOGLE_APPLICATION_CREDENTIALS, BQ_PROJECT_ID, BQ_LOCATION

schema = {"campaign_id": "STRING", "segments_date": "DATE",
          "metrics_cost_micros": "INT64", "fetched_at": "TIMESTAMP"}
table = "my-project.raw_ads.google_campaign_daily"

# Full refresh: the table becomes the DataFrame.
load_dataframe(client, df, table, schema, mode="truncate")     # or "append", "empty"

# Incremental: reopen the last 7 days before the newest loaded date.
start, end = incremental_window(max_value(client, table, "segments_date"))
df = fetch_something(since=start, until=end)                   # any source
replace_window(client, df, table, schema,
               date_column="segments_date", start=start, end=end)

rows = query_dataframe(client, "SELECT * FROM `my-project.raw_ads.x` WHERE d >= @d",
                       [bigquery.ScalarQueryParameter("d", "DATE", start)])
```

`schema` is a `{"column": "TYPE"}` mapping or a list of `bigquery.SchemaField`
(for modes, descriptions or nested fields).

## What it guarantees

- **Explicit schema, exact columns.** The DataFrame must have exactly the
  schema's columns (order does not matter); missing or extra columns raise
  `DataFrameValidationError` before any request. BigQuery never guesses types.
- **No accidental wipe.** An empty DataFrame raises instead of truncating a
  table or erasing a window.
- **Atomic window replacement.** `replace_window` loads into a staging table,
  then deletes the window and inserts the new rows inside one BigQuery
  transaction. A failure at any step leaves the target untouched; the staging
  table is dropped (and expires after 6 hours if the process dies).
- **No duplicates from the window.** Every row must fall inside
  `[start, end]` with a non-empty date; otherwise the next run would not
  delete it.
- **Safe SQL.** Table and column names are validated before going into SQL;
  values go through query parameters.

BigQuery's own failures (permission, schema rejected by an existing table,
quota) surface as the `google.api_core.exceptions` the client raises.

## Things to know

- **`date_column` type:** DATE, DATETIME or TIMESTAMP. TIMESTAMP windows cut at
  the UTC day, in BigQuery and in the DataFrame check alike.
- **First run:** `max_value` returns None when the table is empty or missing,
  and `incremental_window` then covers the last `initial_days` (30).
  `replace_window` creates the table with the schema.
- **Permissions:** the service account needs `BigQuery Data Editor` on the
  dataset and `BigQuery Job User` on the project. `replace_window` also creates
  and drops a `_bq_loader_staging_*` table in the target's dataset.

## Tests

```bash
uv run pytest packages/bq-loader          # offline unit tests
```

Live validation writes to a scratch table and drops it at the end:

```bash
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service_account.json
export BQ_VALIDATION_DATASET=my-project.scratch     # a dataset you can write to
uv run python packages/bq-loader/scripts/validate_live.py
```
