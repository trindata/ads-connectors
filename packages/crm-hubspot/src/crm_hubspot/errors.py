"""Typed failures of the HubSpot UI extraction.

Each subclass tells the orchestrator what to do next. All subclass
RuntimeError so existing `except RuntimeError` handlers keep working.
"""

from __future__ import annotations


class HubSpotError(RuntimeError):
    """Base class for failures of the HubSpot connector."""


class HubSpotSessionError(HubSpotError):
    """The saved session is missing or expired. A person must run `save_session`
    again (it may ask for the 2FA code); retrying the task alone will not help.
    """


class HubSpotUiError(HubSpotError):
    """An expected element of the HubSpot UI did not appear or did not accept
    the click. Usually a UI change or a slow page; a screenshot is saved in
    `debug_dir` when one is set.
    """


class HubSpotExportCancelledError(HubSpotError):
    """HubSpot marked one of this run's exports as cancelled."""


class HubSpotExportTimeoutError(HubSpotError, TimeoutError):
    """Some exports were not ready for download within `max_attempts` polls.

    Attributes:
        missing: Names of the targets that were not downloaded.
        downloaded: Names that were downloaded before the timeout.
    """

    def __init__(self, message: str, *, missing: list[str], downloaded: list[str]) -> None:
        super().__init__(message)
        self.missing = missing
        self.downloaded = downloaded
