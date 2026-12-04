"""Request exports in the HubSpot UI (pt-BR): segments and custom reports.

Requesting only queues the export; HubSpot builds the file in the background
and lists it on the exports page, where `runner` picks it up.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from .errors import HubSpotUiError
from .targets import ExportTarget

# UI labels (pt-BR).
TEXT_EXPORT_SEGMENT = "Exportar segmento"
TEXT_NEXT = "Próximo"
TEXT_ACTIONS = "Ações"
TEXT_EXPORT_UNSUMMARIZED = "Exportar dados não resumidos"
TEXT_EXPORT = "Exportar"

# Waited before clicking "Exportar segmento": the segment page renders its
# button before it is ready to take the click.
SEGMENT_SETTLE_MS = 10000

# HubSpot's notifications side panel (an iframe in #hs-one-nav-root). When it
# opens it covers the report and intercepts clicks on "Ações".
NOTIFICATIONS_IFRAME = "#in-app-notifications-sidebar-iframe"


# =============================================================================
# Helpers
# =============================================================================

def save_screenshot(page, debug_dir: Path | None, name: str, suffix: str = "") -> None:
    """Full-page screenshot into `debug_dir`; never raises."""
    if debug_dir is None:
        return
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        extra = f"_{suffix}" if suffix else ""
        path = debug_dir / f"error_{name}{extra}_{stamp}.png"
        page.screenshot(path=str(path), full_page=True)
        print(f"[DEBUG] Screenshot saved: {path}")
    except Exception as exc:  # noqa: BLE001 - must not mask the original error
        print(f"[DEBUG] Could not save screenshot: {exc}")


def hide_notifications_panel(page) -> None:
    """Hide the notifications iframe so it does not intercept clicks.

    Uses element.style rather than an injected <style>, which HubSpot's CSP may
    block. Call before each interaction: HubSpot can re-render the panel.
    """
    try:
        hidden = page.evaluate(
            """(sel) => {
                const iframe = document.querySelector(sel);
                if (!iframe) return false;
                iframe.style.setProperty('display', 'none', 'important');
                iframe.style.setProperty('pointer-events', 'none', 'important');
                return true;
            }""",
            NOTIFICATIONS_IFRAME,
        )
        if hidden:
            print("[OVERLAY] Notifications panel hidden")
    except Exception as exc:  # noqa: BLE001 - never break the flow over this
        print(f"[WARN] Could not hide the notifications panel: {exc}")


def _menu_items(page) -> list[str]:
    try:
        return [t.strip() for t in page.get_by_role("menuitem").all_inner_texts() if t.strip()]
    except Exception:  # noqa: BLE001
        return []


# =============================================================================
# Segment
# =============================================================================

def export_segment(page, target: ExportTarget, debug_dir: Path | None = None) -> None:
    """"Exportar segmento" -> "Próximo" -> "Exportar" on a segment page."""
    print(f"[EXPORT SEGMENT] {target.name} | {target.hubspot_name}")
    step = "open_page"
    try:
        page.goto(target.url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(SEGMENT_SETTLE_MS)

        step = "export_button"
        button = page.get_by_role("button", name=TEXT_EXPORT_SEGMENT)
        button.wait_for(timeout=15000)
        button.click()

        step = "next_button"
        next_button = page.get_by_role("button", name=TEXT_NEXT)
        next_button.wait_for(timeout=15000)
        next_button.click()

        step = "confirm"
        modal = page.locator('[data-test-id="ExportDialog-modal"]')
        modal.wait_for(timeout=15000)
        confirm = modal.get_by_role("button", name=TEXT_EXPORT)
        confirm.wait_for(timeout=15000)
        confirm.click()

        page.wait_for_timeout(1500)
        print(f"[EXPORT REQUESTED] {target.name}")
    except PlaywrightTimeoutError as exc:
        save_screenshot(page, debug_dir, target.name, step)
        raise HubSpotUiError(
            f"Segment export of {target.name!r} failed at step {step}: {exc}"
        ) from exc


# =============================================================================
# Custom report
# =============================================================================

def _open_actions_and_click_export(page, target: ExportTarget, debug_dir: Path | None,
                                   attempts: int = 3) -> None:
    """Open "Ações" and click "Exportar dados não resumidos".

    The item is rendered as a menuitem, not a button, so every role is accepted.
    """
    # exact=True: avoids "Mais ações" and kebab (⋮) buttons earlier in the DOM.
    actions = page.get_by_role("button", name=TEXT_ACTIONS, exact=True).first
    actions.wait_for(state="visible", timeout=30000)  # report finished rendering

    item = (
        page.get_by_role("menuitem", name=TEXT_EXPORT_UNSUMMARIZED)
        .or_(page.get_by_role("button", name=TEXT_EXPORT_UNSUMMARIZED))
        .or_(page.get_by_role("link", name=TEXT_EXPORT_UNSUMMARIZED))
        .or_(page.get_by_text(TEXT_EXPORT_UNSUMMARIZED, exact=True))
    ).first

    for attempt in range(1, attempts + 1):
        hide_notifications_panel(page)
        try:
            if not item.is_visible():
                if attempt == 1:
                    actions.click(timeout=10000)
                else:
                    # When the filter bar has long labels it scrolls sideways and
                    # "Ações" ends up outside the clickable area; a JS click
                    # ignores layout.
                    print(f"[FALLBACK] JS click on '{TEXT_ACTIONS}'")
                    actions.evaluate(
                        "el => { el.scrollIntoView({block: 'center', inline: 'end'}); el.click(); }"
                    )
            item.wait_for(state="visible", timeout=5000)
            item.click(timeout=10000)
            return
        except PlaywrightTimeoutError as exc:
            reason = str(exc).strip().splitlines()[0] if str(exc).strip() else repr(exc)
            print(f"[RETRY] '{TEXT_ACTIONS}' menu did not show/accept '{TEXT_EXPORT_UNSUMMARIZED}' "
                  f"(attempt {attempt}/{attempts}) | {reason} | menu items: {_menu_items(page)}")
            save_screenshot(page, debug_dir, target.name, f"menu_t{attempt}")
            page.keyboard.press("Escape")
            page.wait_for_timeout(1500)

    raise HubSpotUiError(
        f"Could not click '{TEXT_EXPORT_UNSUMMARIZED}' for {target.name!r} "
        f"after {attempts} attempts."
    )


def _select_xlsx(page, modal) -> None:
    if modal.get_by_text("XLSX", exact=True).first.is_visible():
        return
    dropdown = modal.get_by_role("combobox").or_(modal.get_by_text("CSV", exact=True)).first
    dropdown.wait_for(state="visible", timeout=10000)
    dropdown.click()
    # The options list is usually rendered outside the modal (end of <body>).
    option = (
        page.get_by_role("option", name="XLSX", exact=True)
        .or_(page.get_by_text("XLSX", exact=True))
    ).last
    option.wait_for(state="visible", timeout=10000)
    option.click()
    modal.get_by_text("XLSX", exact=True).first.wait_for(state="visible", timeout=5000)


def export_report(page, target: ExportTarget, debug_dir: Path | None = None) -> None:
    """"Ações" -> "Exportar dados não resumidos" -> XLSX -> "Exportar" on a report page."""
    print(f"[EXPORT REPORT] {target.name} | {target.hubspot_name}")
    step = "open_page"
    try:
        page.goto(target.url, wait_until="domcontentloaded", timeout=60000)

        step = "actions_menu"
        _open_actions_and_click_export(page, target, debug_dir)

        step = "open_modal"
        modal = page.locator('[role="dialog"]').last
        modal.wait_for(state="visible", timeout=15000)

        step = "select_xlsx"
        hide_notifications_panel(page)
        _select_xlsx(page, modal)

        step = "confirm"
        confirm = modal.get_by_role("button", name=TEXT_EXPORT, exact=True)
        confirm.wait_for(state="visible", timeout=15000)
        hide_notifications_panel(page)
        confirm.click()

        try:
            modal.wait_for(state="hidden", timeout=15000)  # export was submitted
        except PlaywrightTimeoutError:
            print(f"[WARN] Export dialog did not close: {target.name}")

        page.wait_for_timeout(1500)
        print(f"[EXPORT REQUESTED] {target.name}")
    except HubSpotUiError:
        save_screenshot(page, debug_dir, target.name, step)
        raise
    except PlaywrightTimeoutError as exc:
        save_screenshot(page, debug_dir, target.name, step)
        raise HubSpotUiError(
            f"Report export of {target.name!r} failed at step {step}: {exc}"
        ) from exc


def request_export(page, target: ExportTarget, debug_dir: Path | None = None) -> None:
    """Request the export of one target, by its kind."""
    if target.kind == "segment":
        export_segment(page, target, debug_dir)
    else:
        export_report(page, target, debug_dir)
