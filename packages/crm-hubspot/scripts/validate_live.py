"""Manual live check against the real HubSpot UI. Not part of the test suite.

Environment:
    HUBSPOT_EMAIL, HUBSPOT_PASSWORD   login (only used when the session expired)
    HUBSPOT_SESSION_FILE              path of the saved session (keep out of git)
    HUBSPOT_EXPORTS_URL               https://app.hubspot.com/exports/<portal_id>/...
    HUBSPOT_TARGET_NAME               HubSpot name of one segment or report
    HUBSPOT_TARGET_URL                its page
    HUBSPOT_TARGET_KIND               "segment" (default) or "report"

Usage:
    uv run python packages/crm-hubspot/scripts/validate_live.py
"""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from pathlib import Path

from crm_hubspot import ExportTarget, export_and_download, read_export, save_session_from_env


def main() -> None:
    session = Path(os.environ["HUBSPOT_SESSION_FILE"])
    print("== stage 1: session")
    save_session_from_env(session)

    print("== stage 2: export and download one target")
    target = ExportTarget(
        name="validate_live",
        hubspot_name=os.environ["HUBSPOT_TARGET_NAME"],
        url=os.environ["HUBSPOT_TARGET_URL"],
        kind=os.environ.get("HUBSPOT_TARGET_KIND", "segment"),
    )
    out = Path(tempfile.mkdtemp(prefix="crm_hubspot_"))
    files = export_and_download(
        session_file=session,
        targets=[target],
        exports_url=os.environ["HUBSPOT_EXPORTS_URL"],
        email=os.environ["HUBSPOT_EMAIL"],
        started_at=datetime.now(),
        download_dir=out,
        max_attempts=20,
        debug_dir=out / "debug",
    )

    print("== stage 3: read the file")
    df = read_export(files[target.name])
    print(f"{files[target.name]}: {len(df)} rows, columns {list(df.columns)}")


if __name__ == "__main__":
    main()
