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
* Cookies are scoped to the exact Canvas host and only ever sent there; no
  third-party or identity-provider cookies are harvested.
* The stored credential file is created with ``0700`` / ``0600`` permissions.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import requests


# Canvas installations use either name depending on whether they run the
# hosted or open-source edition.
SESSION_COOKIE_NAMES = ("canvas_session", "_normandy_session")

# Metadata keys that live beside the cookies in the credential file and must
# never be sent as cookies.
_CREDENTIAL_METADATA = {
    "canvas_host",
    "username",
    "verified_at",
    "session_cookie_name",
    "session_cookie_value",
}

# --------------------------------------------------------------------------- #
# Credential storage
# --------------------------------------------------------------------------- #

CREDENTIALS_DIR = Path.home() / ".config" / "canvas-downloader"
CREDENTIALS_FILE = CREDENTIALS_DIR / "credentials.json"


def session_cookie(credentials: dict):
    """Return ``(name, value)`` for the Canvas session cookie, or ``None``."""
    cookies = credentials.get("all_cookies")
    if isinstance(cookies, dict):
        for name in SESSION_COOKIE_NAMES:
            if cookies.get(name):
                return name, cookies[name]

    name = credentials.get("session_cookie_name")
    value = credentials.get("session_cookie_value")
    if name and value:
        return name, value

    # Backwards compatibility with credentials written before the cookie name
    # was recorded explicitly.
    if credentials.get("canvas_session"):
        return "canvas_session", credentials["canvas_session"]
    return None


def _has_session_cookie(data: dict) -> bool:
    """Return True when ``data`` contains a usable Canvas session cookie."""
    return session_cookie(data) is not None


def load_credentials() -> Optional[dict]:
    """Return persisted credentials if present and usable, else ``None``."""
    if not CREDENTIALS_FILE.exists():
        return None
    try:
        data = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if _has_session_cookie(data):
        return data
    return None


def persist_credentials(credentials: dict) -> None:
    """Persist credentials atomically with owner-only permissions."""
    # Derive the directory from CREDENTIALS_FILE so callers (and tests) can
    # redirect the store without changing CREDENTIALS_DIR as well.
    directory = CREDENTIALS_FILE.parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    # mkstemp creates the file with mode 0600, so the cookie values are never
    # exposed under the process umask, even briefly.
    fd, tmp_name = tempfile.mkstemp(
        prefix=CREDENTIALS_FILE.name + ".",
        dir=str(directory),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(credentials, fh, indent=2)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, CREDENTIALS_FILE)
        os.chmod(CREDENTIALS_FILE, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def clear_credentials() -> bool:
    """Remove persisted credentials. Returns ``True`` if a file was removed."""
    if CREDENTIALS_FILE.exists():
        CREDENTIALS_FILE.unlink()
        return True
    return False


# --------------------------------------------------------------------------- #
# HTTP session helper
# --------------------------------------------------------------------------- #

def _hostname(host: str) -> str:
    """Return the lower-case hostname from a URL or bare host, or ``""``."""
    try:
        parsed = urllib.parse.urlparse(host if "://" in host else "http://" + host)
    except ValueError:
        return ""
    return (parsed.hostname or "").rstrip(".").lower()


def _cookie_domain(host: str):
    """
    Derive the cookie domain for the Canvas host.

    Using the exact hostname (rather than an eTLD+1 guess such as ``.ac.uk``)
    keeps the session cookie from being sent to unrelated hosts under a shared
    public suffix. Returns ``None`` for localhost/IPv6, where the cookie jar
    cannot attach a domain and the request session only talks to that host.
    """
    hostname = _hostname(host)
    if not hostname:
        return None
    try:
        import ipaddress

        address = ipaddress.ip_address(hostname)
    except ValueError:
        # A single-label name such as "localhost" is not accepted as a cookie
        # domain by requests; omit the domain and rely on the single-host
        # session instead.
        return hostname if "." in hostname else None
    return str(address) if address.version == 4 else None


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
    # Prefer the nested cookie store when the caller handed us the whole
    # credential record; otherwise the record itself is the cookie store.
    all_cookies = credentials.get("all_cookies")
    if isinstance(all_cookies, dict) and all_cookies:
        source = all_cookies
    else:
        source = {
            name: value
            for name, value in credentials.items()
            if name not in _CREDENTIAL_METADATA
        }

    # Cookie scoping: only send Canvas cookies to the Canvas host. Mark them
    # Secure for HTTPS hosts so they are never sent over a plaintext connection.
    domain = _cookie_domain(host)
    secure = str(host).lower().startswith("https://")
    for name, value in source.items():
        if not isinstance(value, str):
            continue
        if domain:
            session.cookies.set(name, value, domain=domain, path="/", secure=secure)
        else:
            # IP literal / unparseable / single-label host: send to the host
            # used by this session.
            session.cookies.set(name, value, path="/", secure=secure)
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

    hostname = _hostname(host)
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
        last = ""
        try:
            page.goto(login_url, wait_until="domcontentloaded", timeout=90000)

            # Poll for the session cookie while letting the user finish SSO/MFA.
            deadline = time.time() + max(timeout, 30)
            while True:
                # Ask for only the cookies that would be sent to the Canvas
                # host. This works for hosted and self-hosted instances and
                # avoids harvesting identity-provider cookies.
                harvested = {
                    c["name"]: c["value"]
                    for c in browser.cookies(urls=[host])
                }

                current = page.url
                current_path = urllib.parse.urlparse(current).path
                on_canvas = bool(hostname) and _hostname(current) == hostname
                past_login = on_canvas and "/login" not in current_path and "oauth2" not in current
                has_session = any(name in harvested for name in SESSION_COOKIE_NAMES)

                # Require both a session cookie and a return to Canvas. A stale
                # cookie in the persistent profile must not end the login early.
                if has_session and past_login:
                    return harvested

                if time.time() >= deadline:
                    break

                if current != last:
                    last = current
                    print(f"[auth] current URL: {current}")
                time.sleep(2)

            if not any(name in harvested for name in SESSION_COOKIE_NAMES):
                names = " or ".join(SESSION_COOKIE_NAMES)
                raise RuntimeError(
                    f"No Canvas session cookie ({names}) was found. Did you "
                    "complete the SSO login and MFA in the browser window?"
                )
            raise RuntimeError(
                "Timed out waiting to return to Canvas after SSO. The browser was "
                f"still at {page.url!r}; complete the login and try again."
            )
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
      4. Harvest the cookies scoped to the Canvas host.
      5. Verify via ``/api/v1/users/self``.
      6. Persist and return the credential.
    """
    host = host if "://" in host else "https://" + host
    profile_dir = Path(output_dir) / ".browser-profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    # The persistent Chromium profile stores IdP/SSO session material; keep it
    # private even when the archive directory is more permissive.
    try:
        os.chmod(profile_dir, 0o700)
    except OSError:
        pass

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

    picked = session_cookie({"all_cookies": cookies})
    if picked is None:  # pragma: no cover - _harvest_cookies already checks
        raise RuntimeError("The harvested cookies do not include a session cookie.")
    cookie_name, cookie_value = picked

    credentials = {
        "canvas_host": host,
        "username": username or user.get("login_id") or user.get("name", ""),
        "canvas_session": cookies.get("canvas_session", ""),
        "session_cookie_name": cookie_name,
        "session_cookie_value": cookie_value,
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

    config_path = Path("config.json")
    if not config_path.exists():
        config_path = Path(__file__).resolve().parent.parent / "config.json"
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
    label = credentials.get("username") or username or "your account"
    print(f"[auth] login complete; credentials saved for {label}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
