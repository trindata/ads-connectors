"""Request the exports, then poll the exports page until every file is downloaded."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
from playwright.sync_api import sync_playwright

from .errors import (
    HubSpotExportCancelledError,
    HubSpotExportTimeoutError,
    HubSpotSessionError,
)
from .export_ui import request_export
from .exports_page import (
    ExportRow,
    download_row,
    filter_rows,
    pick_candidates,
    read_exports_table,
    set_page_size_25,
    status_is_available,
    status_is_cancelled,
)
from .session import is_login_url
from .targets import ExportTarget, check_unique


def export_and_download(
    session_file: Path,
    targets: list[ExportTarget],
    exports_url: str,
    email: str,
    started_at: datetime,
    download_dir: Path,
    request_exports: bool = True,
    max_attempts: int = 60,
    interval_ms: int = 30000,
    tolerance_minutes: int = 2,
    headless: bool = False,
    debug_dir: Path | None = None,
) -> dict[str, Path]:
    """Export every target in the HubSpot UI and download the files.

    Args:
        session_file: Playwright storage state written by `save_session`.
        targets: What to export. Names and HubSpot names must be unique.
        exports_url: The account's exports page
            (`https://app.hubspot.com/exports/<portal_id>/...`).
        email: HubSpot user that requests the exports; only rows of this user
            are considered.
        started_at: Start of this run, in the HubSpot user's time zone. Only
            rows requested on that day, at or after
            `started_at - tolerance_minutes`, count as this run's exports.
        download_dir: Where `<target.name>.xlsx` files are saved.
        request_exports: False skips requesting and only downloads exports
            already requested in this window (e.g. to resume a run).
        max_attempts: Polls of the exports page before giving up.
        interval_ms: Wait between polls.
        tolerance_minutes: Slack for clock differences between this machine
            and HubSpot.
        headless: Run Chromium without a window.
        debug_dir: Where to save screenshots of UI failures; None disables them.

    Returns:
        `{target.name: path}` for every target. Complete or loud: any target
        not downloaded raises.

    Raises:
        HubSpotSessionError: Session missing or expired.
        HubSpotUiError: The export could not be requested.
        HubSpotExportCancelledError: HubSpot cancelled one of this run's exports.
        HubSpotExportTimeoutError: Exports not ready after `max_attempts` polls.
    """
    if not targets:
        raise ValueError("No targets to export.")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1.")
    check_unique(targets)
    if not session_file.exists():
        raise HubSpotSessionError(
            f"Session file not found: {session_file}. Run save_session first."
        )
    download_dir.mkdir(parents=True, exist_ok=True)

    since = started_at - timedelta(minutes=tolerance_minutes)
    downloaded: dict[str, Path] = {}
    candidates: dict[str, ExportRow] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        try:
            context = browser.new_context(storage_state=str(session_file), accept_downloads=True)
            page = context.new_page()

            if request_exports:
                for target in targets:
                    request_export(page, target, debug_dir)

            for attempt in range(1, max_attempts + 1):
                print(f"\n[POLL {attempt}/{max_attempts}]")
                page.goto(exports_url, wait_until="domcontentloaded", timeout=60000)
                if is_login_url(page.url):
                    raise HubSpotSessionError("Session invalid or expired. Run save_session again.")

                set_page_size_25(page)
                rows = filter_rows(read_exports_table(page), targets, email, started_at.date())
                candidates = pick_candidates(rows, targets, since, candidates, set(downloaded))

                for target in targets:
                    if target.name in downloaded:
                        continue
                    row = candidates.get(target.name)
                    if row is None:
                        print(f"[WAITING] {target.name} | no row from this run yet")
                        continue
                    if status_is_cancelled(row.status):
                        raise HubSpotExportCancelledError(
                            f"HubSpot cancelled the export of {target.name!r} "
                            f"({row.date} {row.time}, status={row.status!r})."
                        )
                    if not status_is_available(row.status):
                        print(f"[WAITING] {target.name} | {row.date} {row.time} "
                              f"| status={row.status}")
                        continue
                    dest = download_dir / f"{target.name}.xlsx"
                    if download_row(page, row, dest):
                        downloaded[target.name] = dest

                missing = [t.name for t in targets if t.name not in downloaded]
                if not missing:
                    print("[DONE] All exports downloaded.")
                    context.close()
                    return downloaded

                print(f"[PENDING] {missing}")
                if attempt < max_attempts:
                    page.wait_for_timeout(interval_ms)

            context.close()
        finally:
            browser.close()

    raise HubSpotExportTimeoutError(
        f"Exports not ready after {max_attempts} polls: {missing}",
        missing=missing,
        downloaded=sorted(downloaded),
    )


def read_export(path: Path, fetched_at: datetime | None = None) -> pd.DataFrame:
    """Read a downloaded export as text columns plus `fetched_at` (UTC).

    Every column is kept as text (`dtype=str`): typing is the transformation
    layer's job, and text loses nothing. Empty cells are missing values.
    """
    df = pd.read_excel(path, dtype=str)
    ts = pd.Timestamp(fetched_at or datetime.now(UTC))
    df["fetched_at"] = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
    return df
