"""Offline tests for bq-loader: validation, write paths and the window script,
against a fake client that records calls. No network, no real data.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest
from bq_loader import (
    BigQueryTable,
    DataFrameValidationError,
    incremental_window,
    load_dataframe,
    max_value,
    query_dataframe,
    replace_window,
)
from google.api_core import exceptions as gexc
from google.cloud import bigquery

TABLE = "proj-1.raw.daily"
SCHEMA = {"id": "STRING", "day": "DATE", "value": "INT64"}


class FakeJob:
    def __init__(self, result=None, exc=None, job_id="job-1"):
        self._result, self._exc, self.job_id = result, exc, job_id

    def result(self):
        if self._exc:
            raise self._exc
        return self._result


class FakeRows:
    def __init__(self, df):
        self.df = df

    def to_dataframe(self):
        return self.df


class FakeClient:
    def __init__(self, *, query_result=None, query_exc=None, load_exc=None):
        self.calls: list[tuple] = []
        self.query_result, self.query_exc, self.load_exc = query_result, query_exc, load_exc

    def load_table_from_dataframe(self, df, table_id, job_config):
        self.calls.append(("load", table_id, df.copy(), job_config))
        return FakeJob(exc=self.load_exc)

    def query(self, sql, job_config=None):
        self.calls.append(("query", sql, job_config))
        if self.query_exc:
            return FakeJob(exc=self.query_exc)
        return FakeJob(FakeRows(self.query_result))

    def create_table(self, table, exists_ok=False):
        table_id = f"{table.project}.{table.dataset_id}.{table.table_id}"
        self.calls.append(("create", table_id, exists_ok, table.expires))

    def delete_table(self, table_id, not_found_ok=False):
        self.calls.append(("delete", table_id, not_found_ok))

    def kinds(self):
        return [c[0] for c in self.calls]


def frame(days, value=1, **extra):
    return pd.DataFrame({"id": [f"r{i}" for i in range(len(days))],
                         "day": pd.to_datetime(days).date,
                         "value": pd.array([value] * len(days), dtype="Int64"),
                         **extra})


# ==============================================================================
# Table and schema
# ==============================================================================


def test_parse_table_id():
    t = BigQueryTable.parse("example.com:proj.ds.tbl")
    assert (t.project_id, t.dataset, t.table) == ("example.com:proj", "ds", "tbl")
    assert t.sql == "`example.com:proj.ds.tbl`"


@pytest.mark.parametrize("bad", ["ds.tbl", "proj.ds.tb`l", "proj.d s.tbl", "proj.ds."])
def test_rejects_bad_table_id(bad):
    with pytest.raises(ValueError):
        BigQueryTable.parse(bad)


def test_schema_list_of_fields_is_accepted():
    client = FakeClient()
    fields = [bigquery.SchemaField("id", "STRING", mode="REQUIRED"),
              bigquery.SchemaField("day", "DATE"), bigquery.SchemaField("value", "INT64")]
    load_dataframe(client, frame(["2026-01-01"]), TABLE, fields)
    assert client.calls[0][3].schema == fields


def test_schema_duplicates_are_case_insensitive():
    with pytest.raises(ValueError, match="duplicated"):
        load_dataframe(FakeClient(), frame(["2026-01-01"]), TABLE,
                       {"id": "STRING", "ID": "STRING", "day": "DATE", "value": "INT64"})


# ==============================================================================
# load_dataframe
# ==============================================================================


def test_truncate_by_default_and_columns_in_schema_order():
    client = FakeClient()
    df = frame(["2026-01-01", "2026-01-02"])[["value", "day", "id"]]
    result = load_dataframe(client, df, TABLE, SCHEMA)
    _, table_id, sent, config = client.calls[0]
    assert table_id == TABLE
    assert list(sent.columns) == ["id", "day", "value"]
    assert config.write_disposition == bigquery.WriteDisposition.WRITE_TRUNCATE
    assert (result.table, result.rows, result.job_id) == (TABLE, 2, "job-1")


def test_append_mode():
    client = FakeClient()
    load_dataframe(client, frame(["2026-01-01"]), TABLE, SCHEMA, mode="append")
    assert client.calls[0][3].write_disposition == bigquery.WriteDisposition.WRITE_APPEND


def test_unknown_mode():
    with pytest.raises(ValueError, match="mode"):
        load_dataframe(FakeClient(), frame(["2026-01-01"]), TABLE, SCHEMA, mode="replace")


def test_empty_dataframe_never_reaches_bigquery():
    client = FakeClient()
    with pytest.raises(DataFrameValidationError, match="empty"):
        load_dataframe(client, frame([]), TABLE, SCHEMA)
    assert client.calls == []


def test_column_mismatch_names_both_sides():
    df = frame(["2026-01-01"], extra_col=[1]).drop(columns="value")
    expected = r"missing \['value'\], extra \['extra_col'\]"
    with pytest.raises(DataFrameValidationError, match=expected):
        load_dataframe(FakeClient(), df, TABLE, SCHEMA)


def test_duplicated_dataframe_columns():
    df = pd.DataFrame([[1, 2, 3, 4]], columns=["id", "day", "value", "id"])
    with pytest.raises(DataFrameValidationError, match="duplicated"):
        load_dataframe(FakeClient(), df, TABLE, SCHEMA)


def test_load_failure_propagates():
    client = FakeClient(load_exc=gexc.Forbidden("no access"))
    with pytest.raises(gexc.Forbidden):
        load_dataframe(client, frame(["2026-01-01"]), TABLE, SCHEMA)


# ==============================================================================
# replace_window
# ==============================================================================


def test_replace_window_flow_and_script():
    client = FakeClient()
    result = replace_window(client, frame(["2026-01-03", "2026-01-05"]), TABLE, SCHEMA,
                            date_column="day", start="2026-01-03", end=date(2026, 1, 5))
    assert client.kinds() == ["create", "create", "load", "query", "delete"]

    target, staging = client.calls[0], client.calls[1]
    assert target[1] == TABLE and target[2] is True              # exists_ok
    assert staging[1].startswith("proj-1.raw._bq_loader_staging_daily_")
    assert staging[3] is not None                                # expires

    load = client.calls[2]
    assert load[1] == staging[1]
    assert load[3].write_disposition == bigquery.WriteDisposition.WRITE_APPEND

    sql = client.calls[3][1]
    assert "BEGIN TRANSACTION" in sql and "ROLLBACK TRANSACTION" in sql
    assert ("DELETE FROM `proj-1.raw.daily`\n  WHERE `day` BETWEEN DATE '2026-01-03' "
            "AND DATE '2026-01-05'") in sql
    assert "INSERT INTO `proj-1.raw.daily` (`id`, `day`, `value`)" in sql
    assert f"FROM `{staging[1]}`" in sql

    assert client.calls[4] == ("delete", staging[1], True)
    assert result.rows == 2


def test_replace_window_wraps_timestamp_in_date():
    client = FakeClient()
    schema = {"id": "STRING", "ts": "TIMESTAMP", "value": "INT64"}
    df = pd.DataFrame({"id": ["a"], "ts": [pd.Timestamp("2026-01-03 23:30", tz="UTC")],
                       "value": pd.array([1], dtype="Int64")})
    replace_window(client, df, TABLE, schema, date_column="ts",
                   start="2026-01-03", end="2026-01-03")
    assert "WHERE DATE(`ts`) BETWEEN" in client.calls[3][1]


def test_timestamp_window_check_uses_utc_day():
    # 22:30 in São Paulo on the 3rd is 01:30 UTC on the 4th: outside the window.
    df = pd.DataFrame({"id": ["a"],
                       "ts": [pd.Timestamp("2026-01-03 22:30", tz="America/Sao_Paulo")],
                       "value": pd.array([1], dtype="Int64")})
    with pytest.raises(DataFrameValidationError, match="outside"):
        replace_window(FakeClient(), df, TABLE, {"id": "STRING", "ts": "TIMESTAMP",
                                                 "value": "INT64"},
                       date_column="ts", start="2026-01-03", end="2026-01-03")


def test_rows_outside_window_are_refused_before_any_call():
    client = FakeClient()
    with pytest.raises(DataFrameValidationError, match="1 rows .* outside"):
        replace_window(client, frame(["2026-01-02", "2026-01-03"]), TABLE, SCHEMA,
                       date_column="day", start="2026-01-03", end="2026-01-05")
    assert client.calls == []


def test_empty_dates_are_refused():
    df = frame(["2026-01-03", "2026-01-04"])
    df.loc[1, "day"] = None
    with pytest.raises(DataFrameValidationError, match="empty dates"):
        replace_window(FakeClient(), df, TABLE, SCHEMA, date_column="day",
                       start="2026-01-03", end="2026-01-05")


@pytest.mark.parametrize("column, match", [("value", "INT64"), ("nope", "not in the schema"),
                                           ("da`y", "Invalid")])
def test_bad_date_column(column, match):
    with pytest.raises(ValueError, match=match):
        replace_window(FakeClient(), frame(["2026-01-03"]), TABLE, SCHEMA,
                       date_column=column, start="2026-01-03", end="2026-01-03")


def test_start_after_end():
    with pytest.raises(ValueError, match="after"):
        replace_window(FakeClient(), frame(["2026-01-03"]), TABLE, SCHEMA,
                       date_column="day", start="2026-01-04", end="2026-01-03")


def test_staging_is_dropped_when_transaction_fails():
    client = FakeClient(query_exc=gexc.BadRequest("transaction aborted"))
    with pytest.raises(gexc.BadRequest):
        replace_window(client, frame(["2026-01-03"]), TABLE, SCHEMA,
                       date_column="day", start="2026-01-03", end="2026-01-03")
    assert client.kinds()[-1] == "delete"


def test_staging_is_dropped_when_staging_load_fails():
    client = FakeClient(load_exc=gexc.BadRequest("bad rows"))
    with pytest.raises(gexc.BadRequest):
        replace_window(client, frame(["2026-01-03"]), TABLE, SCHEMA,
                       date_column="day", start="2026-01-03", end="2026-01-03")
    assert "query" not in client.kinds()
    assert client.kinds()[-1] == "delete"


# ==============================================================================
# Read
# ==============================================================================


def test_query_dataframe_passes_parameters():
    client = FakeClient(query_result=pd.DataFrame({"x": [1]}))
    param = bigquery.ScalarQueryParameter("d", "DATE", date(2026, 1, 1))
    df = query_dataframe(client, "SELECT 1 AS x WHERE @d IS NOT NULL", [param])
    assert df["x"].tolist() == [1]
    assert client.calls[0][2].query_parameters == [param]


def test_max_value():
    client = FakeClient(query_result=pd.DataFrame({"max_value": [date(2026, 1, 4)]}))
    assert max_value(client, TABLE, "day") == date(2026, 1, 4)
    assert client.calls[0][1] == "SELECT MAX(`day`) AS max_value FROM `proj-1.raw.daily`"


def test_max_value_empty_table_and_missing_table():
    empty = FakeClient(query_result=pd.DataFrame({"max_value": [pd.NaT]}))
    assert max_value(empty, TABLE, "day") is None
    missing = FakeClient(query_exc=gexc.NotFound("no table"))
    assert max_value(missing, TABLE, "day") is None


def test_max_value_other_errors_propagate():
    with pytest.raises(gexc.Forbidden):
        max_value(FakeClient(query_exc=gexc.Forbidden("no")), TABLE, "day")


# ==============================================================================
# incremental_window
# ==============================================================================


TODAY = date(2026, 12, 3)


@pytest.mark.parametrize("last", [None, pd.NaT, float("nan")])
def test_first_run_window(last):
    assert incremental_window(last, today=TODAY) == (date(2026, 11, 3), TODAY)


@pytest.mark.parametrize("last", [date(2026, 12, 1), "2026-12-01",
                                  pd.Timestamp("2026-12-01 10:00")])
def test_lookback_window(last):
    assert incremental_window(last, today=TODAY) == (date(2026, 11, 24), TODAY)


def test_future_last_date_is_clamped_to_today():
    assert incremental_window(date(2027, 1, 1), today=TODAY) == (TODAY, TODAY)
