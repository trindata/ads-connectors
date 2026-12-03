"""Table addresses, schemas and DataFrame checks: everything decided before
the first request to BigQuery.

Identifiers are validated because they end up inside SQL between backticks;
a stray backtick or space would change the statement.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import pandas as pd
from google.cloud import bigquery

from .errors import DataFrameValidationError

# Project IDs may carry a domain prefix ("example.com:my-project").
_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]*$")
_DATASET_RE = re.compile(r"^[A-Za-z0-9_]{1,1024}$")
_TABLE_RE = re.compile(r"^[\w-]{1,1024}$")
_COLUMN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,299}$")

SchemaLike = Sequence[bigquery.SchemaField] | Mapping[str, str]


@dataclass(frozen=True)
class BigQueryTable:
    """Address of one BigQuery table."""

    project_id: str
    dataset: str
    table: str

    def __post_init__(self) -> None:
        for value, pattern, label in ((self.project_id, _PROJECT_RE, "project_id"),
                                      (self.dataset, _DATASET_RE, "dataset"),
                                      (self.table, _TABLE_RE, "table")):
            if not isinstance(value, str) or not pattern.match(value):
                raise ValueError(f"Invalid BigQuery {label}: {value!r}")

    @classmethod
    def parse(cls, full_table_id: str) -> BigQueryTable:
        """Build from "project.dataset.table"."""
        project, sep, rest = full_table_id.rpartition(".")
        if not sep:
            raise ValueError(f"Expected 'project.dataset.table', got {full_table_id!r}")
        project, sep, dataset = project.rpartition(".")
        if not sep:
            raise ValueError(f"Expected 'project.dataset.table', got {full_table_id!r}")
        return cls(project, dataset, rest)

    @property
    def full_table_id(self) -> str:
        return f"{self.project_id}.{self.dataset}.{self.table}"

    @property
    def sql(self) -> str:
        """The table as it goes inside SQL: `project.dataset.table`."""
        return f"`{self.full_table_id}`"

    def __str__(self) -> str:
        return self.full_table_id


def as_table(table: BigQueryTable | str) -> BigQueryTable:
    return table if isinstance(table, BigQueryTable) else BigQueryTable.parse(table)


def check_column_name(name: str) -> str:
    if not isinstance(name, str) or not _COLUMN_RE.match(name):
        raise ValueError(f"Invalid BigQuery column name: {name!r}")
    return name


def normalize_schema(schema: SchemaLike) -> list[bigquery.SchemaField]:
    """Accept a list of SchemaField or a {"column": "TYPE"} mapping.

    The schema is required and must not be empty: the loader never lets
    BigQuery guess types from the DataFrame.
    """
    if isinstance(schema, Mapping):
        fields = [bigquery.SchemaField(name, type_) for name, type_ in schema.items()]
    else:
        fields = list(schema)

    if not fields:
        raise ValueError("Schema is empty: pass every column with its BigQuery type.")
    for field in fields:
        if not isinstance(field, bigquery.SchemaField):
            raise TypeError(f"Schema entries must be SchemaField, got {type(field).__name__}")
        check_column_name(field.name)

    # BigQuery column names are case-insensitive.
    lowered = [f.name.lower() for f in fields]
    duplicated = sorted({n for n in lowered if lowered.count(n) > 1})
    if duplicated:
        raise ValueError(f"Schema has duplicated columns: {duplicated}")
    return fields


def validate_dataframe(df: pd.DataFrame,
                       schema: list[bigquery.SchemaField]) -> pd.DataFrame:
    """Check the DataFrame against the schema; return it in schema order.

    Raises DataFrameValidationError when it is empty (an empty load would
    truncate the table or erase a window), has duplicated columns, or its
    columns differ from the schema in either direction.
    """
    if not isinstance(df, pd.DataFrame):
        raise TypeError(f"Expected a pandas DataFrame, got {type(df).__name__}")
    if df.empty:
        raise DataFrameValidationError(
            "DataFrame is empty: load cancelled so the destination is not "
            "truncated or a window erased by mistake.")
    if df.columns.duplicated().any():
        duplicated = sorted(set(map(str, df.columns[df.columns.duplicated()])))
        raise DataFrameValidationError(f"DataFrame has duplicated columns: {duplicated}")

    expected = [f.name for f in schema]
    columns = list(map(str, df.columns))
    missing = [c for c in expected if c not in columns]
    extra = [c for c in columns if c not in expected]
    if missing or extra:
        raise DataFrameValidationError(
            f"DataFrame columns do not match the schema: missing {missing}, extra {extra}")

    return df[expected]
