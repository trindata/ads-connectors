"""HubSpot connector: exports segments and custom reports through the HubSpot UI
(Playwright) and downloads the files.
"""

from __future__ import annotations

from .errors import (
    HubSpotError,
    HubSpotExportCancelledError,
    HubSpotExportTimeoutError,
    HubSpotSessionError,
    HubSpotUiError,
)
from .exports_page import ExportRow
from .runner import export_and_download, read_export
from .session import save_session, save_session_from_env
from .targets import ExportKind, ExportTarget, targets_from_dict

__all__ = ["export_and_download",
           "read_export",
           "save_session",
           "save_session_from_env",
           "ExportTarget",
           "ExportKind",
           "ExportRow",
           "targets_from_dict",
           "HubSpotError",
           "HubSpotSessionError",
           "HubSpotUiError",
           "HubSpotExportCancelledError",
           "HubSpotExportTimeoutError"]
