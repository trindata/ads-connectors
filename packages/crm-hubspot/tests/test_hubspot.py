"""Offline tests for crm-hubspot: status rules, row parsing, candidate choice,
targets and read_export. No browser, no network, synthetic data only.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pandas as pd
import pytest
from crm_hubspot import ExportTarget, read_export, targets_from_dict
from crm_hubspot.exports_page import (
    filter_rows,
    is_better,
    normalize_text,
    pick_candidates,
    row_from_cells,
    status_is_available,
    status_is_cancelled,
    status_is_processing,
    status_priority,
)
from crm_hubspot.targets import check_unique

EMAIL = "bot@example.com"
SEG = ExportTarget("contacts", "[MKT] Contatos", "https://app.hubspot.com/x/1", "segment")
REP = ExportTarget("deals", "[MKT] Negócios", "https://app.hubspot.com/x/2", "report")


def row(name=SEG.hubspot_name, status="Download disponível", count="10",
        email=EMAIL, day="04/12/2026", time="10:00", index=0):
    return row_from_cells(index, name, status, [
        f"{name}\n{status}", "Lista", count, f"Bot\n{email}", f"{day}\n{time}",
    ])


# --- status ---------------------------------------------------------------

@pytest.mark.parametrize(
    "text", ["Download disponível", "  DOWNLOAD   DISPONIVEL ", "download disponível!"]
)
def test_available(text):
    assert status_is_available(text)
    assert status_priority(text) == 3


def test_other_statuses():
    assert status_is_processing("Processando...")
    assert status_is_cancelled("Cancelado")
    assert status_priority("Processando") == 2
    assert status_priority("Cancelado") == 1
    assert status_priority("") == status_priority(None) == 0


def test_normalize_drops_accents():
    assert normalize_text(" Ação  Ç ") == "acao c"


# --- rows -----------------------------------------------------------------

def test_row_from_cells():
    r = row(count="1.234", time="09:05")
    assert r.user_name == "Bot" and r.user_email == EMAIL
    assert r.created_at == datetime(2026, 12, 4, 9, 5)
    assert r.exported_count_int == 1234
    assert r.key == (SEG.hubspot_name, EMAIL, "04/12/2026", "09:05")


def test_row_with_missing_user_and_date_lines():
    r = row_from_cells(0, "x", "", ["x", "", "", "Bot", "04/12/2026"])
    assert r.user_email is None and r.time is None


def test_filter_rows_keeps_target_user_and_day():
    rows = [
        row(),
        row(name="other"),
        row(email="someone@example.com"),
        row(day="03/12/2026"),
        row(name=REP.hubspot_name),
    ]
    kept = filter_rows(rows, [SEG, REP], EMAIL, date(2026, 12, 4))
    assert [r.hubspot_name for r in kept] == [SEG.hubspot_name, REP.hubspot_name]


# --- candidate choice -----------------------------------------------------

def test_is_better_rules():
    assert is_better(row(), None)
    assert is_better(row(time="10:01"), row(time="10:00", status="Download disponível"))
    assert not is_better(row(time="09:59"), row(time="10:00"))
    assert is_better(row(status="Download disponível"), row(status="Processando"))
    # numeric, not textual, count comparison: "10" beats "9"
    assert is_better(row(count="10"), row(count="9"))


def test_pick_candidates_ignores_older_than_since_and_done():
    since = datetime(2026, 12, 4, 9, 58)
    rows = [row(time="09:50"), row(time="10:00", status="Processando"),
            row(name=REP.hubspot_name, time="10:01")]
    picked = pick_candidates(rows, [SEG, REP], since, {}, done={"deals"})
    assert set(picked) == {"contacts"}
    assert picked["contacts"].time == "10:00"


def test_pick_candidates_keeps_earlier_choice_until_better():
    since = datetime(2026, 12, 4, 9, 0)
    first = pick_candidates([row(time="10:00", status="Processando")], [SEG], since, {}, set())
    # row scrolled off the page: earlier candidate is kept
    assert pick_candidates([], [SEG], since, first, set()) == first
    later = pick_candidates([row(time="10:00")], [SEG], since, first, set())
    assert status_is_available(later["contacts"].status)


# --- targets --------------------------------------------------------------

def test_targets_from_legacy_dict():
    legacy = {
        "contacts": {"nome_hubspot": "[MKT] Contatos", "link_exportacao": "https://a"},
        "deals": {"nome_hubspot": "[MKT] Negócios", "link_exportacao": "https://b",
                  "kind": "segment"},
    }
    targets = targets_from_dict(legacy, kind="report")
    assert [(t.name, t.kind) for t in targets] == [("contacts", "report"), ("deals", "segment")]


def test_target_validation():
    with pytest.raises(ValueError):
        ExportTarget("a", "b", "https://c", kind="csv")
    with pytest.raises(ValueError):
        ExportTarget("", "b", "https://c")
    with pytest.raises(ValueError, match="hubspot_name"):
        check_unique([SEG, ExportTarget("other", SEG.hubspot_name, "https://d")])


# --- read_export ----------------------------------------------------------

def test_read_export_keeps_text(tmp_path):
    path = tmp_path / "contacts.xlsx"
    pd.DataFrame({"id": ["007", "42"], "valor": ["1,50", None]}).to_excel(path, index=False)
    df = read_export(path, fetched_at=datetime(2026, 12, 4, 12, tzinfo=UTC))
    assert df["id"].tolist() == ["007", "42"]
    assert df["valor"].isna().tolist() == [False, True]
    assert str(df["fetched_at"].dt.tz) == "UTC"
