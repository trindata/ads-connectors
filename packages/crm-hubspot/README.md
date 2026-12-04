# crm-hubspot

HubSpot connector that drives the HubSpot UI with Playwright: it requests the
export of segments and custom reports, polls the exports page until each file
is ready and downloads it as `.xlsx`. It is a port of the
`injestao_playwright` service; moving segments to the HubSpot API is a later step.

```python
from datetime import datetime
from pathlib import Path

from crm_hubspot import ExportTarget, export_and_download, read_export, save_session_from_env

session = Path("secrets/hubspot_session.json")
save_session_from_env(session)          # HUBSPOT_EMAIL / HUBSPOT_PASSWORD; 2FA done by a person

targets = [
    ExportTarget("contacts", "[MKT] Contatos 2026",
                 "https://app.hubspot.com/advanced-builder/<portal>/report/<id>", kind="report"),
    ExportTarget("crm_contacts", "[MKT] Metrificação CRM - Contatos",
                 "https://app.hubspot.com/contacts/<portal>/objectLists/<id>/filters"),
]
files = export_and_download(
    session_file=session,
    targets=targets,
    exports_url="https://app.hubspot.com/exports/<portal>/...",
    email="user-who-exports@example.com",
    started_at=datetime.now(),
    download_dir=Path("downloads"),
)
contacts = read_export(files["contacts"])   # every column as text, plus fetched_at (UTC)
```

The old `dict_relatorios` config converts with
`targets_from_dict(dict_relatorios, kind="report")`.

## Setup

```bash
uv sync --all-packages
uv run playwright install chromium      # once per machine
```

## What it guarantees

- **Complete or loud:** returns `{name: path}` only when every target was
  downloaded. Otherwise it raises a typed error:
  - `HubSpotSessionError`: session file missing or expired; run `save_session` again.
  - `HubSpotUiError`: a button or menu did not appear (screenshot in `debug_dir`).
  - `HubSpotExportCancelledError`: HubSpot cancelled one of this run's exports.
  - `HubSpotExportTimeoutError`: not ready after `max_attempts` polls; carries
    `missing` and `downloaded`.
- **Only this run's files:** a row counts only when it has the target's
  HubSpot name, was requested by `email`, on `started_at`'s day, at or after
  `started_at - tolerance_minutes`. Among those the newest wins, then the best
  status, then the largest record count. A chosen row is found again by
  (name, user, date, time) before clicking, so rows shifting do not matter.
- **Lossless raw:** `read_export` keeps every column as text.

## Things to know

- **pt-BR UI only.** Buttons are found by their Portuguese labels ("Exportar
  segmento", "Ações", "Exportar dados não resumidos", "Download disponível")
  and dates are read as dd/mm/yyyy. The HubSpot user must keep that language.
- **Time zone.** Table times are in the HubSpot user's zone; pass `started_at`
  in that zone.
- **First page only.** The exports page is set to 25 rows per page and only
  that page is read. More than about 25 exports in the window can hide a row.
- **Export near midnight.** A run that crosses midnight misses rows requested
  after it (same day filter as the original service).
- **Session file is a secret.** It holds HubSpot auth cookies; keep it out of git.
- **UI changes break it.** HubSpot can rename or move a button at any time;
  `HubSpotUiError` plus the screenshot shows where.

## Tests

```bash
uv run pytest packages/crm-hubspot      # offline unit tests (no browser)
```

Live check against HubSpot (see the script's docstring for the variables):

```bash
uv run python packages/crm-hubspot/scripts/validate_live.py
```
