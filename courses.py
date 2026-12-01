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
from canvasapi.exceptions import ResourceDoesNotExist


# --------------------------------------------------------------------------- #
# Path sanitization
# --------------------------------------------------------------------------- #

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_SEPARATORS = re.compile(r"[/\\]")
_TRAILING_SPACE = re.compile(r" +$")
_TRAILING_DOTS = re.compile(r"\.{2,}$")
_LEADING_DOTS = re.compile(r"^\.{2,}")


def safe_name(name: str) -> str:
    """Sanitize a single path component so it can't escape or break."""
    name = str(name)
    name = _CONTROL_CHARS.sub("_", name)
    # Canvas names are untrusted: a file name or page title of "../../etc/x"
    # must not become a path. Flatten separators before joining components.
    name = _UNSAFE_SEPARATORS.sub("_", name)
    name = _LEADING_DOTS.sub("", name)   # strip leading ".."
    name = _TRAILING_DOTS.sub("", name)  # strip trailing ".."
    name = _TRAILING_SPACE.sub("", name)
    name = name.strip()
    if name in ("", ".", ".."):
        return "unnamed"
    return name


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
                 get_config: Callable[[], dict], max_attempts: int = 5) -> bool:
    """
    Stream a single file to ``dest`` atomically, honoring rate limits.

    Returns ``True`` when the file was written and ``False`` when Canvas
    refused it (403/404) and a ``.skip`` note was written instead. Raises on
    unrecoverable errors so the caller can count a failure.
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
                return True
        except requests.HTTPError as exc:
            # 403/404 that are not 429 -> skip with an honest note.
            if exc.response is not None and exc.response.status_code in (403, 404):
                dest.parent.mkdir(parents=True, exist_ok=True)
                note = dest.with_suffix(dest.suffix + ".skip")
                note.write_text(
                    f"# Skipped: {exc.response.status_code} for {url}\n",
                    encoding="utf-8",
                )
                return False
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
    tmp = dest.with_suffix(dest.suffix + ".part")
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
    failed = 0
    pages = 0

    # --- Syllabus ------------------------------------------------------- #
    if flags.get("download_syllabus"):
        loaded = getattr(course, "_syllabus_loaded", True)
        syllabus = getattr(course, "syllabus", None) or getattr(course, "syllabus_body", None)
        if syllabus:
            _write_text_atomic(course_dir / "Syllabus.txt", html.unescape(syllabus))
        elif loaded:
            _write_text_atomic(course_dir / "Syllabus.txt", "# No syllabus\n")
        # else: the detail fetch failed, so leave any previously archived
        # Syllabus.txt alone instead of overwriting it with a placeholder.

    # --- Files ---------------------------------------------------------- #
    # The course files index (/api/v1/courses/:id/files) is frequently blocked
    # (403) for student accounts on hosted Canvas, so we fall back to walking the
    # course *modules*: each module's page bodies embed href links to the real
    # files (/courses/:id/files/:file_id), which download correctly with
    # ?download=1.
    if flags.get("download_files"):
        try:
            course_id = getattr(course, "id", "")
            module_files = _download_files_via_modules(
                session, host, course_id, course_dir, bool(flags.get("skip_images"))
            )
        except Exception as exc:  # noqa: BLE001 - report incomplete archive
            failed += 1
            print(f"[courses] could not resolve files for {course_name}: {exc}")

        if not module_files:
            print(f"[courses] no downloadable files found for {course_name}.")

        skip_images = bool(flags.get("skip_images"))
        _IMAGE_EXT = {
            ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".tiff", ".svg", ".ico",
        }

        with ThreadPoolExecutor(max_workers=min(get_config().get("concurrency", 5), 15)) as pool:
            futures = []
            for file_url, dest in module_files:
                # Optionally skip image files (e.g. diagrams, photos, flowcharts).
                if skip_images and dest.suffix.lower() in _IMAGE_EXT:
                    skipped += 1
                    continue
                futures.append(
                    (pool.submit(_stream_file, session, file_url, dest, get_config), file_url)
                )

            for fut, file_url in futures:
                try:
                    if fut.result():
                        downloaded += 1
                    else:
                        skipped += 1
                except Exception as exc:  # noqa: BLE001 - log and continue
                    failed += 1
                    print(f"[courses] error downloading {file_url}: {exc}")

    # --- Pages ---------------------------------------------------------- #
    if flags.get("download_pages"):
        try:
            page_list = list(course.get_pages())
        except ResourceDoesNotExist:
            # 404 -> the course simply has no pages. Not a failure.
            page_list = []
        except Exception as exc:  # noqa: BLE001 - report incomplete archive
            failed += 1
            page_list = []
            print(f"[courses] could not list pages for {course_name}: {exc}")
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
                    futures.append((pool.submit(_write_text_atomic, dest, body), title))
                else:
                    slug = getattr(page, "url", "")
                    raw_url = f"{host}/courses/{course_id}/wiki/raw/{slug}" if slug else ""
                    fetched = _fetch_text(session, raw_url, get_config)
                    fallback = f"# {title}\n\n" + (fetched or "") if fetched else "# page unavailable\n"
                    futures.append((pool.submit(_write_text_atomic, dest, fallback), title))
            for fut, title in futures:
                try:
                    fut.result()
                    pages += 1
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    print(f"[courses] error writing page {title!r}: {exc}")

    return {
        "course": course_name,
        "files": downloaded,
        "skipped": skipped,
        "failed": failed,
        "pages": pages,
    }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _iter_all(get_collection: Callable[[], list]) -> list:
    """
    Fetch and flatten the list returned by a ``get_*`` callable (e.g.
    ``course.get_files``). canvasapi already paginates internally, so this just
    materializes the result. Errors propagate so the caller can report an
    incomplete archive instead of silently claiming the course is empty.
    """
    return list(get_collection())


def _extract_file_id(url: str) -> Optional[str]:
    """Extract the numeric Canvas file id from a /courses/:id/files/:file_id URL."""
    match = re.search(r"/files/(\d+)", url)
    return match.group(1) if match else None


# Image content types we treat as "skip when skip_images is set".
_IMAGE_CONTENT_TYPES = ("image/",)

# Matches the Canvas "Download" button inside a file *preview* page. Canvas
# serves an HTML preview viewer for some files (e.g. PDFs) instead of the raw
# file; that page links to the real download via this URL.
_DOWNLOAD_LINK_RE = re.compile(r"/courses/\d+/files/\d+/download\?download_frd=1")


def _iter_file_links(body: str):
    """
    Parse a Canvas module page body and yield ``(href, filename, folder)`` tuples
    for every embedded file link.

    ``filename`` comes from the link ``title`` attribute (falling back to the link
    text); ``folder`` is the nearest preceding heading (h2/h3), which Canvas
    renders as the file's containing folder/section. Both are returned raw so the
    caller can sanitize them. This preserves the course's original folder
    hierarchy rather than flattening every file under the course directory.
    """
    current_folder = ""
    for tag in re.finditer(r"<a([^\>]*)>([^<]*)</a>", body):
        attrs, link_text = tag.group(1), tag.group(2)
        href_m = re.search(r'href="([^"]+)"', attrs)
        if not href_m:
            continue
        title_m = re.search(r'title="([^"]*)"', attrs)
        filename = (title_m.group(1) if title_m else link_text).strip()
        # The nearest preceding heading is the file's containing folder.
        headings = re.findall(r"<(h[23])[^>]*>(.*?)</\1>", body[: tag.start()], re.S)
        if headings:
            current_folder = re.sub(r"<[^>]+>", "", headings[-1][1]).strip()
            current_folder = re.sub(r"^&nbsp;", "", current_folder).strip()
        yield href_m.group(1), filename, current_folder


def _classify_file(session: requests.Session, file_url: str) -> tuple[str, bool, Optional[str]]:
    """
    Resolve a Canvas file URL into ``(local_name, is_image, download_url)``.

    The local name comes from the attachment metadata ``display_name`` when
    available. ``is_image`` is determined from the response ``Content-Type``
    header (reliable) rather than the filename suffix, because Canvas preview
    links return raw bytes whose metadata has no extension.

    Canvas sometimes serves a *preview* HTML page instead of the raw file (e.g.
    for PDFs). When the response is HTML, we parse it to find the real download
    link (``/courses/:id/files/:file_id/download?download_frd=1``) and return it
    as ``download_url`` so the caller fetches the actual file rather than the
    HTML preview. ``download_url`` is ``None`` when no preview page is involved.
    """
    try:
        meta = session.get(file_url, timeout=30.0)
        if meta.status_code != 200:
            file_id = _extract_file_id(file_url)
            return (f"file_{file_id}" if file_id else "unnamed", False, None)
        content_type = (meta.headers.get("Content-Type") or "").lower()
        file_id = _extract_file_id(file_url)

        # HTML response -> preview page. Extract the real download link so we
        # fetch the actual file instead of saving the HTML preview.
        if content_type.startswith("text/html") and meta.text:
            match = _DOWNLOAD_LINK_RE.search(meta.text)
            if match:
                # Make the root-relative link absolute using the original URL's
                # scheme + host (e.g. "https://canvas.example.edu").
                scheme_host = file_url[:file_url.index("/", file_url.index("://") + 3)]
                download_url = scheme_host + match.group(0)
                return (f"file_{file_id}" if file_id else "unnamed", False, download_url)

        is_image = content_type.startswith(_IMAGE_CONTENT_TYPES)
        if is_image:
            # Images are reached via /preview (raw bytes); fall back to id-based name.
            return (f"file_{file_id}" if file_id else "unnamed", True, None)
        data = meta.json()
        if isinstance(data, dict):
            name = (data.get("attachment") or {}).get("display_name")
            if name:
                return (safe_name(str(name)), False, None)
    except (requests.RequestException, ValueError, TypeError):
        pass
    file_id = _extract_file_id(file_url)
    return (f"file_{file_id}" if file_id else "unnamed", False, None)


def _download_files_via_modules(
    session: requests.Session, host: str, course_id, course_dir: Optional[Path] = None,
    skip_images: bool = False,
) -> list:
    """
    Extract downloadable file URLs from a course's modules.

    The course files index endpoint (``/api/v1/courses/:id/files``) is often
    blocked with 403 for student accounts on hosted Canvas, but files are
    embedded within module *page* bodies. Each page hrefs the real files as
    ``/courses/:course_id/files/:file_id``, which resolve to the actual file
    when requested with ``?download=1``. This walks modules -> module items ->
    page bodies to collect those URLs, returning a list of
    ``(download_url, local_path)`` tuples ready for streaming.
    """
    host_base = host if "://" in host else "https://" + host

    results: list = []
    seen_ids: set = set()

    try:
        modules_resp = session.get(
            f"{host_base}/api/v1/courses/{course_id}/modules", timeout=30.0
        )
    except requests.RequestException as exc:
        print(f"[courses] could not list modules: {exc}")
        return results

    if modules_resp.status_code != 200:
        print(
            f"[courses] modules listing returned HTTP {modules_resp.status_code}; "
            "file extraction skipped."
        )
        return results

    for module in modules_resp.json():
        module_id = module.get("id")
        try:
            items_resp = session.get(
                f"{host_base}/api/v1/courses/{course_id}/modules/{module_id}/items",
                timeout=30.0,
            )
        except requests.RequestException as exc:
            print(f"[courses] could not list module items: {exc}")
            continue
        if items_resp.status_code != 200:
            continue

        for item in items_resp.json():
            if item.get("type") != "Page":
                continue
            page_url = item.get("url")
            if not page_url:
                continue
            try:
                page_resp = session.get(page_url, timeout=30.0)
            except requests.RequestException:
                continue
            if page_resp.status_code != 200:
                continue

            body = html.unescape(page_resp.json().get("body", ""))
            # Each file link carries its Canvas folder (the enclosing heading) and
            # its display name (the link title); preserve both so the archive keeps
            # the course's original folder hierarchy instead of flattening every file
            # under the course directory.
            for href, link_title, folder in _iter_file_links(body):
                # _iter_file_links returns the raw href, which Canvas renders as a
                # full URL (scheme + host). Use it directly; only prepend the host
                # base for the rare relative href, mirroring the original
                # "host_base + match" behaviour for path-only links.
                full_url = href if "://" in href else f"{host_base}{href}"
                file_id = _extract_file_id(full_url)
                if not file_id or file_id in seen_ids:
                    continue
                seen_ids.add(file_id)
                local_name, is_image, download_url = _classify_file(session, full_url)
                # Skip image files when requested (detected via Content-Type).
                if skip_images and is_image:
                    continue
                # Prefer the display name shown in the module (link title); fall back
                # to the metadata-derived name from _classify_file when the title is
                # empty.
                display = (link_title or "").strip()
                final_name = display if display else local_name
                # Place the file under its containing folder inside the course dir,
                # preserving Canvas's folder hierarchy. Fall back to the bare file
                # name when no course dir is supplied (defensive).
                if course_dir is not None:
                    dest = course_dir / (safe_name(folder) if folder else ".")
                    dest = dest / safe_name(final_name)
                else:
                    head = safe_name(folder) if folder else "unnamed"
                    dest = Path(head) / safe_name(final_name)
                # When the file was reached via a preview HTML page, Canvas needs
                # the "download_frd=1" link to return the real file. Otherwise
                # fall back to appending "?download=1" to the base URL; this strips
                # any existing query string (e.g. "?wrap=1") so we don't produce a
                # malformed "?wrap=1?download=1", which Canvas treats as a JSON
                # metadata request rather than the raw file.
                if download_url is not None:
                    results.append((download_url, dest))
                else:
                    base_url = full_url.split("?")[0]
                    results.append((f"{base_url}?download=1", dest))

    return results


def get_name(course) -> str:
    """Best-effort human-readable course name (prefer the human name)."""
    for attr in ("name", "course_code", "id"):
        value = getattr(course, attr, None)
        if value:
            return str(value)
    return "course"
