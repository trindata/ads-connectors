"""The HubSpot exports page: read its table, pick this run's rows, download them.

The pure part (status rules, row parsing, candidate selection) is separate from
the Playwright part so it can be unit-tested without a browser.

The page is read in the pt-BR UI: dates come as dd/mm/yyyy and hh:mm in the
HubSpot user's time zone, and statuses as "Download disponível",
"Processando", "Cancelado".
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .targets import ExportTarget

DOWNLOAD_BUTTON = '[data-selenium-test="export-download-button"]'
TABLE_ROWS = "table tbody tr"


# =============================================================================
# Status
# =============================================================================

def normalize_text(value: str | None) -> str:
    """Lowercase, collapse whitespace, drop accents ("Disponível" -> "disponivel")."""
    if value is None:
        return ""
    text = " ".join(str(value).strip().lower().split())
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def status_is_available(status: str | None) -> bool:
    return "download disponivel" in normalize_text(status)


def status_is_processing(status: str | None) -> bool:
    return "processando" in normalize_text(status)


def status_is_cancelled(status: str | None) -> bool:
    return "cancelado" in normalize_text(status)


def status_priority(status: str | None) -> int:
    if status_is_available(status):
        return 3
    if status_is_processing(status):
        return 2
    if status_is_cancelled(status):
        return 1
    return 0


# =============================================================================
# Rows
# =============================================================================

@dataclass(frozen=True)
class ExportRow:
    """One row of the exports table."""

    row_index: int
    hubspot_name: str
    status: str
    source: str
    exported_count: str
    user_name: str | None
    user_email: str | None
    date: str | None   # dd/mm/yyyy
    time: str | None   # hh:mm

    @property
    def created_at(self) -> datetime:
        """When the export was requested (naive, HubSpot user's time zone)."""
        return datetime.strptime(f"{self.date} {self.time}", "%d/%m/%Y %H:%M")

    @property
    def key(self) -> tuple:
        """Identifies the same export across page reloads (the row index does not)."""
        return (self.hubspot_name, self.user_email, self.date, self.time)

    @property
    def exported_count_int(self) -> int:
        """Exported record count as a number ("1.234" -> 1234); 0 when unknown."""
        digits = re.sub(r"\D", "", self.exported_count or "")
        return int(digits) if digits else 0


def _split_two(text: str) -> tuple[str | None, str | None]:
    parts = [p.strip() for p in (text or "").strip().split("\n")]
    first = parts[0] if parts and parts[0] else None
    second = parts[1] if len(parts) > 1 and parts[1] else None
    return first, second


def row_from_cells(row_index: int, name: str, status: str, cells: list[str]) -> ExportRow:
    """Build an ExportRow from the texts of one table row.

    Args:
        row_index: Position of the row in the table.
        name: Text of the download button (the export's name).
        status: Text of the first <span> of the first cell.
        cells: inner_text of every <td>; at least 5.
    """
    user_name, user_email = _split_two(cells[3])
    day, time = _split_two(cells[4])
    return ExportRow(
        row_index=row_index,
        hubspot_name=name.strip(),
        status=status.strip(),
        source=cells[1].strip(),
        exported_count=cells[2].strip(),
        user_name=user_name,
        user_email=user_email,
        date=day,
        time=time,
    )


def filter_rows(
    rows: list[ExportRow],
    targets: list[ExportTarget],
    email: str,
    day: date,
) -> list[ExportRow]:
    """Keep rows of a target's HubSpot name, requested by `email` on `day`."""
    names = {t.hubspot_name for t in targets}
    kept = []
    for row in rows:
        if row.hubspot_name not in names or row.user_email != email or not row.date:
            continue
        if datetime.strptime(row.date, "%d/%m/%Y").date() != day:
            continue
        kept.append(row)
    return kept


def is_better(new: ExportRow, current: ExportRow | None) -> bool:
    """Newer timestamp wins; on a tie, better status; then larger record count."""
    if current is None:
        return True
    if new.created_at != current.created_at:
        return new.created_at > current.created_at
    if status_priority(new.status) != status_priority(current.status):
        return status_priority(new.status) > status_priority(current.status)
    return new.exported_count_int > current.exported_count_int


def pick_candidates(
    rows: list[ExportRow],
    targets: list[ExportTarget],
    since: datetime,
    current: dict[str, ExportRow],
    done: set[str],
) -> dict[str, ExportRow]:
    """Best row per target among rows requested at or after `since`.

    A candidate from an earlier poll is kept unless a better row shows up, so
    the choice only moves forward. Targets in `done` are left as they are.
    """
    updated = dict(current)
    for target in targets:
        if target.name in done:
            continue
        best = updated.get(target.name)
        for row in rows:
            if row.hubspot_name != target.hubspot_name or row.created_at < since:
                continue
            if is_better(row, best):
                best = row
        if best is not None:
            updated[target.name] = best
    return updated


# =============================================================================
# Playwright
# =============================================================================

def set_page_size_25(page) -> None:
    """Show 25 exports per page instead of the default 10."""
    if page.get_by_text("25 por página").first.is_visible():
        return
    button = page.get_by_text("10 por página").first
    button.wait_for(timeout=15000)
    button.click()
    option = page.get_by_text("25 por página").last
    option.wait_for(timeout=15000)
    option.click()
    page.get_by_text("25 por página").first.wait_for(timeout=15000)


def _iter_table(page):
    """Yield (ExportRow, download button locator) for each export row on the page."""
    rows = page.locator(TABLE_ROWS)
    for i in range(rows.count()):
        cols = rows.nth(i).locator("td")
        if cols.count() < 5:
            continue
        first = cols.nth(0)
        button = first.locator(DOWNLOAD_BUTTON)
        if button.count() == 0:
            continue
        spans = first.locator("span")
        status = spans.first.inner_text() if spans.count() > 0 else ""
        cells = [cols.nth(c).inner_text() for c in range(5)]
        yield row_from_cells(i, button.inner_text(), status, cells), button


def read_exports_table(page) -> list[ExportRow]:
    """Every export row visible on the current page of the table."""
    return [row for row, _ in _iter_table(page)]


def download_row(page, target_row: ExportRow, dest: Path) -> bool:
    """Click the download button of `target_row` and save the file to `dest`.

    The row is found again by its key, since rows shift as new exports arrive.

    Returns:
        True when the file was saved; False when the row is not on the page or
        not available yet (try again on the next poll).
    """
    for row, button in _iter_table(page):
        if row.key != target_row.key:
            continue
        if not status_is_available(row.status):
            print(f"[WAITING] {row.hubspot_name} | status={row.status}")
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        print(f"[DOWNLOAD] {row.hubspot_name} | row={row.row_index} | "
              f"{row.date} {row.time} -> {dest}")
        with page.expect_download(timeout=60000) as info:
            button.first.click()
        info.value.save_as(str(dest))
        print(f"[DOWNLOAD OK] {dest}")
        return True
    print(f"[RETRY] Row not found in the table: {target_row.hubspot_name} "
          f"{target_row.date} {target_row.time}")
    return False
