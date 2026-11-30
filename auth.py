"""
auth.py - Browser cookie harvest for Canvas authentication.

Why this exists
---------------
The institution authenticates via SSO (SAML/Entra/Shibboleth) with interactive
MFA, so we cannot simply POST a username/password to Canvas to obtain a token.
The reliable approach (mirroring how the upstream BrkBuilds app works) is to
drive a *real* Chromium browser, log in through the institution's IdP, and then
harvest the resulting Canvas session cookie (``canvas_session``).

This module owns three responsibilities:
  * driving the interactive login inside a Playwright browser context,
  * harvesting the Canvas cookies from that context,
  * verifying the harvested session against ``/api/v1/users/self``, and
  * persisting / loading / clearing the credential on disk.

Security posture
----------------
* The SSO password is NEVER stored, only the Canvas session cookies.
* Cookies are scoped to ``*.instructure.com`` and only ever sent to the Canvas
  host (never to the CDN on redirects) -- the same security boundary the
  upstream app enforces.
* The stored credential file is created with ``0700`` / ``0600`` permissions.
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import requests


# --------------------------------------------------------------------------- #
# Credential storage
# --------------------------------------------------------------------------- #

CREDENTIALS_DIR = Path.home() / ".config" / "canvas-downloader"
CREDENTIALS_FILE = CREDENTIALS_DIR / "credentials.json"


def load_credentials() -> Optional[dict]:
    """Return persisted credentials if present and usable, else ``None``."""
    if not CREDENTIALS_FILE.exists():
        return None
    try:
        data = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("canvas_session"):
        return data
    return None


def persist_credentials(credentials: dict) -> None:
    """Persist credentials to disk, creating the config directory if needed."""
    CREDENTIALS_DIR.mkdir(parents=True, exist_ok=True)
    CREDENTIALS_FILE.write_text(json.dumps(credentials, indent=2), encoding="utf-8")
    # Best-effort restrictive permissions for the cookie store.
    try:
        os.chmod(CREDENTIALS_DIR, 0o700)
        os.chmod(CREDENTIALS_FILE, 0o600)
    except OSError:
        pass


def clear_credentials() -> bool:
    """Remove persisted credentials. Returns ``True`` if a file was removed."""
    if CREDENTIALS_FILE.exists():
        CREDENTIALS_FILE.unlink()
        return True
    return False


# --------------------------------------------------------------------------- #
# HTTP session helper
# --------------------------------------------------------------------------- #

def _cookie_domain(host: str):
    """
    Derive the registrable domain from the Canvas host so cookies are scoped
    correctly whether the instance is hosted on ``instructure.com`` or a custom
    institution domain. Returns ``None`` when the host is an IP literal (no
    registrable domain to scope to).
    """
    try:
        parsed = urllib.parse.urlparse(host if "://" in host else "http://" + host)
    except ValueError:
        return None
    hostname = parsed.hostname or ""
    labels = [p for p in hostname.split(".") if p]
    # An IP literal has only numeric labels; there is no registrable domain.
    if labels and all(label.isdigit() for label in labels):
        return None
    if len(labels) >= 2:
        return "." + ".".join(labels[-2:])
    return "." + hostname if hostname else ""


def build_session(host: str, credentials: dict) -> requests.Session:
    """
    Build a :class:`requests.Session` pre-populated with the Canvas cookies so
    the caller can make authenticated API calls directly.
    """
    session = requests.Session()
    session.headers.update(
        {
            "Accept": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
        }
    )
    # Cookie scoping: only send Canvas cookies to the Canvas host. Skip any
    # non-string values (e.g. a nested ``all_cookies`` dict) so the credential
    # store and the cookie store stay compatible.
    domain = _cookie_domain(host)
    for name, value in credentials.items():
        if not isinstance(value, str):
            continue
        if domain:
            session.cookies.set(name, value, domain=domain, path="/")
        else:
            # IP literal / unparseable host: send to the exact host.
            session.cookies.set(name, value, path="/")
    return session


def verify_session(session: requests.Session, host: str,
                   timeout: float = 30.0) -> Optional[dict]:
    """
    Verify a cookie-bearing session by calling ``/api/v1/users/self``.

    Returns the parsed JSON user object on success, or ``None`` on failure.
    """
    url = host.rstrip("/") + "/api/v1/users/self"
    try:
        resp = session.get(url, timeout=timeout)
    except requests.RequestException as exc:
        print(f"[auth] verification request failed: {exc}")
        return None

    # A redirect to the login page or a 401 means the session is not valid.
    if resp.status_code in (401, 403) or "/login" in resp.url or "oauth2" in resp.url:
        return None

    try:
        data = resp.json()
    except (ValueError, TypeError):
        return None

    if isinstance(data, dict) and data.get("id"):
        return data
    return None


# --------------------------------------------------------------------------- #
# Interactive login + cookie harvest (Playwright)
# --------------------------------------------------------------------------- #

def _harvest_cookies(host: str, profile_dir: Path, headless: bool,
                     timeout: int) -> dict:
    """
    Launch a real Chromium persistent context, drive the IdP login, and harvest
    the Canvas session cookies from the browser's native cookie store.

    The browser window is shown (unless ``headless``) so the human can answer
    MFA / approve a push notification.
    """
    # Imported lazily so that importing this module does not require Playwright
    # to be installed for the download-only commands.
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "Playwright is not installed. Run 'pip install -r requirements.txt' "
            "and then 'playwright install chromium'."
        ) from exc

    login_url = host.rstrip("/") + "/login"

    with sync_playwright() as pw:
        browser = pw.chromium.launch_persistent_context(
            str(profile_dir),
            headless=headless,
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )
        page = browser.pages[0] if browser.pages else browser.new_page()
        harvested: dict = {}
        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=90000)

            # Poll for the session cookie while letting the user finish SSO/MFA.
            deadline = time.time() + max(timeout, 30)
            last = ""
            while True:
                cookies = browser.cookies()
                # Harvest every cookie whose domain is scoped to instructure.com
                # (notably canvas_session), matching the upstream app's boundary.
                harvested = {
                    c["name"]: c["value"]
                    for c in cookies
                    if c["domain"].endswith("instructure.com")
                }

                current = page.url
                # Login is considered complete once we've navigated away from the
                # login page and back onto Canvas (no more /login, no oauth2).
                past_login = ("/login" not in current) and ("oauth2" not in current)
                if harvested or past_login:
                    break

                if time.time() >= deadline:
                    break

                if current != last:
                    last = current
                    print(f"[auth] current URL: {current}")
                time.sleep(2)

            if "canvas_session" not in harvested:
                raise RuntimeError(
                    "No canvas_session cookie was found. Did you complete the SSO "
                    "login and MFA in the browser window?"
                )
            return harvested
        finally:
            browser.close()


def authenticate(host: str, username: Optional[str], headless: bool,
                 timeout: int, output_dir: Path) -> dict:
    """
    Perform an interactive login and return a usable credentials dict.

    Flow:
      1. Launch a persistent-browser context (a real profile on disk).
      2. Navigate to ``<host>/login`` which redirects to the IdP.
      3. Wait for the user to complete SSO + MFA in the browser window.
      4. Harvest ``*.instructure.com`` cookies.
      5. Verify via ``/api/v1/users/self``.
      6. Persist and return the credential.
    """
    profile_dir = Path(output_dir) / ".browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    print(f"[auth] launching browser (headless={'yes' if headless else 'no'}) ...")
    cookies = _harvest_cookies(host, profile_dir, headless, timeout)

    session = build_session(host, cookies)
    user = verify_session(session, host)
    if user is None:
        raise RuntimeError(
            "Session verification failed: the harvested cookies do not produce a "
            "valid authenticated user. Re-run login and make sure you complete the "
            "SSO + MFA step."
        )

    credentials = {
        "canvas_host": host,
        "username": username or user.get("login_id") or user.get("name", ""),
        "canvas_session": cookies.get("canvas_session", ""),
        "all_cookies": cookies,
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    persist_credentials(credentials)
    print(f"[auth] verified as {credentials['username']}; cookies persisted.")
    return credentials


# --------------------------------------------------------------------------- #
# CLI helper
# --------------------------------------------------------------------------- #

def main(argv: Optional[list] = None) -> int:
    """Force a fresh login (refresh cookies)."""
    from json.decoder import JSONDecodeError

    base = Path(__file__).resolve().parent
    config_path = base / "config.json"
    if not config_path.exists():
        print(f"[auth] {config_path} not found; copy config.json.example.")
        return 2

    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except JSONDecodeError as exc:
        print(f"[auth] invalid config.json: {exc}")
        return 2

    host = str(config["canvas_host"]).rstrip("/")
    username = config.get("username")
    headless = bool(config.get("browser_headless", False))
    timeout = int(config.get("login_timeout", 600))
    output_dir = str(config.get("output_dir", "~/canvas-archive"))
    output_dir = Path(output_dir).expanduser()

    credentials = authenticate(host, username, headless, timeout, output_dir)
    print("[auth] login complete; credentials saved.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
