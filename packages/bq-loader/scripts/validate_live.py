"""Live validation of bq-loader against a real BigQuery dataset.

It creates one scratch table in BQ_VALIDATION_DATASET, exercises every write
path on synthetic rows, and drops the table at the end. Nothing else in the
dataset is touched.

    GOOGLE_APPLICATION_CREDENTIALS   service-account JSON (or gcloud ADC)
    BQ_VALIDATION_DATASET            "project.dataset" you can write to
    BQ_LOCATION                      optional, defaults to "US"

Run from the repository root:

    uv run python packages/bq-loader/scripts/validate_live.py

Every check prints OK or FALHOU; exit code 1 when any check fails.
"""

from __future__ import annotations

import os
import sys
import uuid
from datetime import UTC, date, datetime

import pandas as pd
from bq_loader import (
    DataFrameValidationError,
    create_client,
    incremental_window,
    load_dataframe,
    max_value,
    query_dataframe,
    replace_window,
)

try:
    DATASET = os.environ["BQ_VALIDATION_DATASET"]
except KeyError as missing:
    sys.exit(f"Defina a variável de ambiente {missing} antes de rodar a validação.")

PROJECT = DATASET.split(".")[0]
TABLE = f"{DATASET}.bq_loader_validation_{uuid.uuid4().hex[:8]}"
SCHEMA = {"id": "STRING", "day": "DATE", "value": "INT64", "loaded_at": "TIMESTAMP"}

failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"  [{'OK' if ok else 'FALHOU'}] {name}" + (f" — {detail}" if detail else ""))


def frame(days: list[str], value: int) -> pd.DataFrame:
    return pd.DataFrame({"id": [f"row-{d}" for d in days],
                         "day": pd.to_datetime(days).date,
                         "value": pd.array([value] * len(days), dtype="Int64"),
                         "loaded_at": pd.Timestamp(datetime.now(UTC))})


def rows() -> pd.DataFrame:
    return query_dataframe(client, f"SELECT day, value FROM `{TABLE}` ORDER BY day")


client = create_client(PROJECT, location=os.environ.get("BQ_LOCATION") or "US")
print(f"Tabela de teste: {TABLE}")
try:
    check("max_value em tabela inexistente é None", max_value(client, TABLE, "day") is None)

    load_dataframe(client, frame(["2026-01-01", "2026-01-02", "2026-01-03"], 1),
                   TABLE, SCHEMA, mode="truncate")
    check("truncate grava 3 linhas", len(rows()) == 3)

    load_dataframe(client, frame(["2026-01-04"], 1), TABLE, SCHEMA, mode="append")
    check("append soma 1 linha", len(rows()) == 4)

    last = max_value(client, TABLE, "day")
    check("max_value lê a maior data", last == date(2026, 1, 4), str(last))
    start, _ = incremental_window(last, lookback_days=1, today=date(2026, 1, 5))
    check("janela reabre 1 dia", start == date(2026, 1, 3), str(start))

    replace_window(client, frame(["2026-01-03", "2026-01-04", "2026-01-05"], 2),
                   TABLE, SCHEMA, date_column="day", start=start, end=date(2026, 1, 5))
    got = rows()
    check("replace_window troca só a janela",
          got["value"].tolist() == [1, 1, 2, 2, 2], got["value"].tolist())

    try:
        load_dataframe(client, frame([], 0), TABLE, SCHEMA)
        check("DataFrame vazio é recusado", False)
    except DataFrameValidationError:
        check("DataFrame vazio é recusado", len(rows()) == 5)

    leftovers = query_dataframe(
        client, f"SELECT table_name FROM `{DATASET}`.INFORMATION_SCHEMA.TABLES "
                "WHERE table_name LIKE '_bq_loader_staging_%'")
    check("nenhuma tabela de staging sobrou", leftovers.empty, f"{len(leftovers)} sobraram")
finally:
    client.delete_table(TABLE, not_found_ok=True)
    print(f"Tabela de teste removida: {TABLE}")

sys.exit(1 if failures else 0)
