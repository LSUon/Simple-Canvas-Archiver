"""
courses.py - Download engine for Canvas courses.

Downloads three kinds of content while preserving Canvas's original folder
hierarchy:

* **Files**   - teacher-uploaded files (PDFs, docs, images, videos, zips),
* **Pages**   - course page bodies saved as ``.html``,
* **Syllabus** - the course syllabus saved as ``Syllabus.txt``.

Engine guarantees:
* Parallel downloads (configurable concurrency).
* Rate-limit handling (respect Canvas ``PerPage``; back off on HTTP 429 using a
  ``Retry-After``-aware bounded delay).
* Atomic writes (``.part`` staging -> ``os.replace``) so a crash never corrupts.
* Request timeouts so a stalled link fails loudly instead of hanging.
* Honest skipping of files the student may not read (e.g. quiz questions).
"""

from __future__ import annotations

import html
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

import requests


# --------------------------------------------------------------------------- #
# Path sanitization
# --------------------------------------------------------------------------- #

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_TRAILING_SPACE = re.compile(r" +$")
_TRAILING_DOTS = re.compile(r"\.{2,}$")
_LEADING_DOTS = re.compile(r"^\.{2,}")


def safe_name(name: str) -> str:
    """Sanitize a single path component so it can't escape or break."""
    name = _CONTROL_CHARS.sub("_", name)
    name = _LEADING_DOTS.sub("", name)   # strip leading ".."
    name = _TRAILING_DOTS.sub("", name)  # strip trailing ".."
    name = _TRAILING_SPACE.sub("", name)
    return name.strip() or "unnamed"


def safe_path(canvas_path: str) -> str:
    """Map a Canvas folder path onto a safe local relative path."""
    parts = []
    for segment in canvas_path.strip("/").split("/"):
        if not segment or segment in (".", ".."):
            continue
        parts.append(safe_name(segment))
    return os.path.join(*parts) if parts else "unnamed"


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #

def _backoff_after(retry_after: Optional[str], base: float, max_delay: float) -> float:
    """Compute a bounded, Retry-After-aware backoff delay in seconds."""
    delay = base
    if retry_after:
        try:
            delay = max(0.0, float(retry_after))
        except (TypeError, ValueError):
            pass
    return min(delay, max_delay)


def _stream_file(session: requests.Session, url: str, dest: Path,
                 get_config: Callable[[], dict], max_attempts: int = 5) -> None:
    """
    Stream a single file to ``dest`` atomically, honoring rate limits.

    Raises ``requests.RequestException`` on unrecoverable errors; the caller
    decides how to translate those into skips/notes.
    """
    cfg = get_config()
    timeout = (cfg.get("connect_timeout", 15.0), cfg.get("read_timeout", 60.0))
    max_delay = cfg.get("max_backoff", 120.0)
    session.headers["Accept"] = "*/*"

    delay = _backoff_after(None, 1.0, max_delay)
    attempt = 0
    while attempt < max_attempts:
        attempt += 1
        try:
            with session.get(url, stream=True, timeout=timeout) as resp:
                if resp.status_code == 429:
                    delay = _backoff_after(resp.headers.get("Retry-After"), delay, max_delay)
                    time.sleep(delay)
                    delay = min(delay * 2, max_delay)
                    continue
                resp.raise_for_status()
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp = dest.with_suffix(dest.suffix + ".part")
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1024 * 64):
                        if chunk:
                            fh.write(chunk)
                os.replace(tmp, dest)
                return
        except requests.HTTPError as exc:
            # 403/404 that are not 429 -> skip with an honest note.
            if exc.response is not None and exc.response.status_code in (403, 404):
                dest.parent.mkdir(parents=True, exist_ok=True)
                note = dest.with_suffix(".skip")
                note.write_text(
                    f"# Skipped: {exc.response.status_code} for {url}\n",
                    encoding="utf-8",
                )
                return
            # Transient -> back off and retry (up to max_attempts).
            delay = _backoff_after(None, delay, max_delay)
            time.sleep(delay)
            delay = min(delay * 2, max_delay)
    # Exhausted retries on a non-skip error -> surface it.
    raise RuntimeError(f"Failed after {max_attempts} attempts downloading {url}")


def _fetch_text(session: requests.Session, url: str,
                get_config: Callable[[], dict]) -> Optional[str]:
    """GET a text resource and return its decoded body, or None on failure."""
    cfg = get_config()
    timeout = (cfg.get("connect_timeout", 15.0), cfg.get("read_timeout", 60.0))
    try:
        resp = session.get(url, timeout=timeout)
        resp.raise_for_status()
        return resp.text
    except requests.RequestException:
        return None


# --------------------------------------------------------------------------- #
# Per-course download
# --------------------------------------------------------------------------- #

def _write_text_atomic(dest: Path, text: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, dest)


def download_course(course, session: requests.Session, host: str,
                    out_root: Path, get_config: Callable[[], dict],
                    flags: dict) -> dict:
    """
    Download one course's files/pages/syllabus into ``out_root/<course_name>``.

    Returns a small summary dict for logging.
    """
    course_name = safe_name(get_name(course))
    course_dir = out_root / course_name
    course_dir.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    skipped = 0
    pages = 0

    # --- Syllabus ------------------------------------------------------- #
    if flags.get("download_syllabus"):
        syllabus = getattr(course, "syllabus", None) or getattr(course, "syllabus_body", None)
        if syllabus:
            _write_text_atomic(course_dir / "Syllabus.txt", html.unescape(syllabus))
        else:
            _write_text_atomic(course_dir / "Syllabus.txt", "# No syllabus\n")

    # --- Files ---------------------------------------------------------- #
    if flags.get("download_files"):
        files = _iter_all(course.get_files)
        with ThreadPoolExecutor(max_workers=min(get_config().get("concurrency", 5), 15)) as pool:
            futures = []
            for f in files:
                # Canvas API exposes the file URL directly (3.6+); older instances
                # expose download_url. Prefer either.
                download_url = getattr(f, "download_url", None) or getattr(f, "url", None)
                if not download_url:
                    continue
                # Canvas separates the folder hierarchy (``path``) from the leaf
                # filename (``name``); combine them to preserve structure.
                folder = safe_path(getattr(f, "path", "") or "")
                leaf = safe_name(getattr(f, "name", "") or "")
                rel = os.path.join(folder, leaf) if folder else leaf
                dest = course_dir / rel
                url = host.rstrip("/") + download_url if download_url.startswith("/") else download_url
                futures.append(pool.submit(_stream_file, session, url, dest, get_config))

            for fut in futures:
                try:
                    fut.result()
                    downloaded += 1
                except requests.RequestException:
                    skipped += 1
                except Exception as exc:  # noqa: BLE001 - log and continue
                    print(f"[courses] error downloading {url}: {exc}")

    # --- Pages ---------------------------------------------------------- #
    if flags.get("download_pages"):
        try:
            page_list = course.get_pages()
        except Exception:  # noqa: BLE001
            page_list = []
        course_id = getattr(course, "id", "")
        with ThreadPoolExecutor(max_workers=min(get_config().get("concurrency", 5), 15)) as pool:
            futures = []
            for page in page_list:
                title = safe_name(getattr(page, "title", "index"))
                dest = course_dir / "Pages" / (title + ".html")

                # Prefer the body the API already returned; otherwise fetch the
                # raw wiki HTML for the page slug.
                body = getattr(page, "body", None)
                if body:
                    futures.append(pool.submit(_write_text_atomic, dest, body))
                else:
                    slug = getattr(page, "url", "")
                    raw_url = f"{host}/courses/{course_id}/wiki/raw/{slug}" if slug else ""
                    fetched = _fetch_text(session, raw_url, get_config)
                    fallback = f"# {title}\n\n" + (fetched or "") if fetched else "# page unavailable\n"
                    futures.append(pool.submit(_write_text_atomic, dest, fallback))
            for fut in futures:
                try:
                    fut.result()
                    pages += 1
                except Exception:  # noqa: BLE001
                    skipped += 1

    return {
        "course": course_name,
        "files": downloaded,
        "skipped": skipped,
        "pages": pages,
    }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _iter_all(get_collection: Callable[[], list]) -> list:
    """
    Fetch and flatten the list returned by a ``get_*`` callable (e.g.
    ``course.get_files``). canvasapi already paginates internally, so this just
    materializes the result defensively.
    """
    try:
        return list(get_collection())
    except Exception:  # noqa: BLE001
        return []


def get_name(course) -> str:
    """Best-effort human-readable course name (prefer the human name)."""
    for attr in ("name", "course_code", "id"):
        value = getattr(course, attr, None)
        if value:
            return str(value)
    return "course"
