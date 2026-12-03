"""BigQuery sink: loads DataFrames with an explicit schema."""

from __future__ import annotations

from .errors import DataFrameValidationError, LoaderError
from .loader import (
    LoadResult,
    create_client,
    incremental_window,
    load_client_from_env,
    load_dataframe,
    max_value,
    query_dataframe,
    replace_window,
)
from .table import BigQueryTable

__all__ = ["load_dataframe",
           "replace_window",
           "query_dataframe",
           "max_value",
           "incremental_window",
           "create_client",
           "load_client_from_env",
           "BigQueryTable",
           "LoadResult",
           "LoaderError",
           "DataFrameValidationError"]
