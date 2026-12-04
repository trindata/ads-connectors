"""HubSpot login and the saved browser session (Playwright storage state).

The session file holds HubSpot's auth cookies: treat it as a secret and keep
it out of the repository.
"""

from __future__ import annotations

import os
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .errors import HubSpotSessionError

DEFAULT_LOGIN_URL = "https://app.hubspot.com/login"


def is_login_url(url: str) -> bool:
    """True when HubSpot sent the browser to the login or 2FA page."""
    url = url.lower()
    return "login" in url or "two-factor" in url


def _settle(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PlaywrightTimeoutError:
        pass


def save_session(
    session_file: Path,
    email: str,
    password: str,
    login_url: str = DEFAULT_LOGIN_URL,
    mfa_timeout_ms: int = 180000,
) -> None:
    """Make sure `session_file` holds a valid HubSpot session.

    Reuses the file when it still opens HubSpot logged in. Otherwise logs in
    with `email` and `password` in a visible browser and waits up to
    `mfa_timeout_ms` for a person to finish 2FA, then saves the session.
    """
    session_file.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        try:
            if session_file.exists():
                context = browser.new_context(storage_state=str(session_file))
                page = context.new_page()
                page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
                _settle(page)
                valid = not is_login_url(page.url)
                context.close()
                if valid:
                    print("[SESSION] Saved session is valid; no login needed.")
                    return
                print("[SESSION] Saved session expired or invalid.")

            context = browser.new_context()
            page = context.new_page()
            page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
            _settle(page)

            if is_login_url(page.url):
                print("[SESSION] Logging in...")
                page.get_by_label("E-mail").fill(email)
                page.get_by_role("button", name="Continuar").click()
                page.locator('[data-test-id="password-input-field"]').fill(password)
                page.locator('[data-test-id="password-login-submit"]').click()
                try:
                    # Wait for 2FA (done by a person) and the redirect.
                    page.wait_for_function(
                        """() => {
                            const url = window.location.href.toLowerCase();
                            return !url.includes('login') && !url.includes('two-factor');
                        }""",
                        timeout=mfa_timeout_ms,
                    )
                except PlaywrightTimeoutError as exc:
                    raise HubSpotSessionError(
                        f"Login did not finish within {mfa_timeout_ms / 1000:.0f} s (2FA pending?)."
                    ) from exc

            context.storage_state(path=str(session_file))
            print(f"[SESSION] Saved to {session_file.resolve()}")
            context.close()
        finally:
            browser.close()


def save_session_from_env(session_file: Path, login_url: str = DEFAULT_LOGIN_URL) -> None:
    """`save_session` with HUBSPOT_EMAIL and HUBSPOT_PASSWORD from the environment."""
    try:
        email, password = os.environ["HUBSPOT_EMAIL"], os.environ["HUBSPOT_PASSWORD"]
    except KeyError as exc:
        raise HubSpotSessionError(f"Missing environment variable {exc.args[0]}") from exc
    save_session(session_file, email, password, login_url=login_url)
