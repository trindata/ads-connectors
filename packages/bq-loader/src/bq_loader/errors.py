"""Errors the loader raises itself, before anything reaches BigQuery.

Failures BigQuery reports (permission denied, schema rejected, quota) surface
as the `google.api_core.exceptions` the client raises; they are not wrapped.
"""

from __future__ import annotations


class LoaderError(RuntimeError):
    """Base class for failures the loader detects on its own."""


class DataFrameValidationError(LoaderError, ValueError):
    """The DataFrame cannot be loaded as given: empty, duplicated columns,
    columns that do not match the schema, or rows outside the window.
    Nothing was written.
    """
