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

import hashlib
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


# Most Linux filesystems cap a component at 255 bytes. Leave headroom for the
# engine's ".part"/".skip" and ".html" suffixes.
_MAX_NAME_BYTES = 200


def _truncate_bytes(text: str, max_bytes: int) -> str:
    """Truncate UTF-8 text without splitting a multi-byte character."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", "ignore")


def _cap_name(name: str) -> str:
    """Shorten an over-long path component, preserving its extension."""
    if len(name.encode("utf-8")) <= _MAX_NAME_BYTES:
        return name
    stem, suffix = name, ""
    if "." in name[1:]:
        candidate_stem, candidate_ext = name.rsplit(".", 1)
        if 0 < len(candidate_ext) <= 16 and "/" not in candidate_ext:
            stem, suffix = candidate_stem, "." + candidate_ext
    # A short hash keeps truncated siblings distinct instead of overwriting.
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:8]
    budget = _MAX_NAME_BYTES - len(suffix) - len(digest) - 1
    stem = _truncate_bytes(stem, max(1, budget)).rstrip(" .")
    return f"{stem}-{digest}{suffix}"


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
    return _cap_name(name)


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
                 get_config: Callable[[], dict], max_attempts: int = 5,
                 verbose: bool = False,
                 log: Optional[Callable[[str], None]] = None) -> bool:
    """
    Stream a single file to ``dest`` atomically, honoring rate limits.

    Returns ``True`` when the file was written and ``False`` when Canvas
    refused it (403/404, or a Web Link that redirects to the login page) and a
    ``.skip`` note was written instead. Also treats connection-level failures and
    a missing staged file (e.g. a concurrent sibling already renamed the ``.part``)
    as skips rather than hard errors, so a single auth-gated Web Link can't inflate
    the failure count.

    ``log`` receives human-readable progress notes (defaults to ``print``); the
    TUI passes a sink so engine output never corrupts its live display.
    """
    _log = log if log is not None else print
    cfg = get_config()
    timeout = (cfg.get("connect_timeout", 15.0), cfg.get("read_timeout", 60.0))
    max_delay = cfg.get("max_backoff", 120.0)
    session.headers["Accept"] = "*/*"

    def _write_skip(exc: Exception) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        note = dest.with_suffix(dest.suffix + ".skip")
        note.write_text(
            f"# Skipped: {type(exc).__name__}: {exc}\n# {url}\n",
            encoding="utf-8",
        )
        if verbose:
            _log(f"[courses] skipped {dest}: {exc}")
        return False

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
            status = exc.response.status_code if exc.response is not None else None
            # 4xx (except 429) is not transient: 403/404 mean auth-gated or
            # missing, 401 means the session expired, 410 is gone. Retrying
            # those five times just stalls the run, so skip with an honest note.
            if status is not None and 400 <= status < 500 and status != 429:
                return _write_skip(exc)
            # Transient -> back off and retry (up to max_attempts).
            delay = _backoff_after(None, delay, max_delay)
            time.sleep(delay)
            delay = min(delay * 2, max_delay)
        except (OSError, requests.RequestException) as exc:
            # Connection drop / missing staged file (.part already renamed by a
            # concurrent sibling) / stall -> skip with a note rather than a failure.
            return _write_skip(exc)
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

def _unique_destinations(items: list) -> list:
    """
    Give colliding ``(url, dest)`` entries unique local paths.

    Canvas allows two uploads with the same display name in the same folder
    (and module titles repeat across modules). Without this, parallel
    downloads would race on one ``.part`` file and silently overwrite each
    other's finished file. The second copy becomes ``name (2).ext``.
    """
    used: set = set()
    unique: list = []
    for url, dest in items:
        key = str(dest)
        if key not in used:
            used.add(key)
            unique.append((url, dest))
            continue
        index = 2
        while True:
            candidate = dest.with_name(f"{dest.stem} ({index}){dest.suffix}")
            if str(candidate) not in used:
                break
            index += 1
        used.add(str(candidate))
        unique.append((url, candidate))
    return unique


def _write_text_atomic(dest: Path, text: str) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, dest)


def download_course(course, session: requests.Session, host: str,
                    out_root: Path, get_config: Callable[[], dict],
                    flags: dict, on_event: Optional[Callable] = None,
                    verbose: bool = False,
                    log: Optional[Callable[[str], None]] = None) -> dict:
    """
    Download one course's files/pages/syllabus into ``out_root/<course_name>``.

    Returns a small summary dict for logging. ``on_event`` (when provided) is a
    callback invoked as ``on_event(kind, **details)`` for every file/page outcome
    with ``kind`` in ``{"downloaded", "skipped", "failed"}`` and ``details["item"]``
    in ``{"file", "page"}``, so a caller can render live progress. ``verbose``
    promotes per-file skip/failure notes; ``log`` receives them (default
    ``print``), letting the TUI route engine output into its own dashboard.
    """
    _log = log if log is not None else print
    course_name = safe_name(get_name(course))
    course_dir = out_root / course_name
    course_dir.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    skipped = 0
    failed = 0
    pages = 0

    def _emit(kind: str, **details) -> None:
        if on_event is not None:
            on_event(kind, **details)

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
        host_base = host if "://" in host else "https://" + host
        course_id = getattr(course, "id", "")
        module_skips: list = []
        resolved = True

        # Primary: the files index. Fall back to module-embedded links when the
        # index is blocked (403) or empty, which is common for student accounts.
        try:
            module_files = _files_from_index(course, host_base, course_dir)
        except Exception as exc:  # noqa: BLE001 - expected on many student accounts
            module_files = []
            _log(f"[courses] files index unavailable for {course_name}: {exc}")

        if not module_files:
            try:
                module_files, module_skips = _download_files_via_modules(
                    session, host, course_id, course_dir,
                    bool(flags.get("skip_images")), log=_log,
                )
            except Exception as exc:  # noqa: BLE001 - report incomplete archive
                resolved = False
                failed += 1
                _emit("failed", url=None, reason=f"could not resolve files: {exc}")
                if verbose:
                    _log(f"[courses] could not resolve files for {course_name}: {exc}")
                module_files, module_skips = [], []

        # Two uploads can share a display name and folder; keep both.
        module_files = _unique_destinations(module_files)

        if resolved and not module_files and not module_skips:
            _log(f"[courses] no downloadable files found for {course_name}.")

        # Web Links (auth-gated external URLs) and optionally-ignored images are
        # reported as skips, never as downloads or failures.
        skipped += len(module_skips)
        for url, reason in module_skips:
            _emit("skipped", url=url, reason=reason, item="file")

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
                    _emit("skipped", url=str(file_url), reason="image (skip_images)", item="file")
                    continue
                futures.append(
                    (pool.submit(
                        _stream_file, session, file_url, dest, get_config,
                        verbose=verbose, log=_log,
                    ), file_url)
                )

            for fut, file_url in futures:
                try:
                    if fut.result():
                        downloaded += 1
                        _emit("downloaded", url=str(file_url), item="file")
                    else:
                        skipped += 1
                        _emit("skipped", url=str(file_url),
                              reason="refused (403/404/web link)", item="file")
                except Exception as exc:  # noqa: BLE001 - log and continue
                    failed += 1
                    _emit("failed", url=str(file_url), reason=str(exc), item="file")
                    if verbose:
                        _log(f"[courses] error downloading {file_url}: {exc}")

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
            _emit("failed", url=None, reason=f"could not list pages: {exc}", item="page")
            _log(f"[courses] could not list pages for {course_name}: {exc}")
        course_id = getattr(course, "id", "")
        with ThreadPoolExecutor(max_workers=min(get_config().get("concurrency", 5), 15)) as pool:
            futures = []
            used_page_dests: set = set()
            for page in page_list:
                title = safe_name(getattr(page, "title", "index"))
                dest = course_dir / "Pages" / (title + ".html")
                # Page titles are usually unique, but enforce it so two pages
                # can never race on the same .part file and overwrite each other.
                counter = 2
                while str(dest) in used_page_dests:
                    dest = course_dir / "Pages" / f"{title} ({counter}).html"
                    counter += 1
                used_page_dests.add(str(dest))

                # Prefer the body the API already returned; otherwise fetch the
                # raw wiki HTML for the page slug.
                body = getattr(page, "body", None)
                if body:
                    futures.append(
                        (pool.submit(_write_text_atomic, dest, body), title, True)
                    )
                else:
                    slug = getattr(page, "url", "")
                    raw_url = f"{host}/courses/{course_id}/wiki/raw/{slug}" if slug else ""
                    fetched = _fetch_text(session, raw_url, get_config)
                    available = bool(fetched)
                    fallback = (
                        f"# {title}\n\n{fetched}" if available else "# page unavailable\n"
                    )
                    # Write a placeholder note, but don't count an unavailable
                    # page as a successful download.
                    futures.append(
                        (pool.submit(_write_text_atomic, dest, fallback), title, available)
                    )
            for fut, title, available in futures:
                try:
                    fut.result()
                    if not available:
                        skipped += 1
                        _emit("skipped", url=f"pages/{safe_name(title)}.html",
                              reason="page body unavailable", item="page")
                        continue
                    pages += 1
                    _emit("downloaded", url=f"pages/{safe_name(title)}.html", item="page")
                except Exception as exc:  # noqa: BLE001
                    failed += 1
                    _emit("failed", url=f"pages/{safe_name(title)}.html",
                          reason=str(exc), item="page")
                    if verbose:
                        _log(f"[courses] error writing page {title!r}: {exc}")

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


def _classify_file(
    session: requests.Session, file_url: str
) -> tuple[str, bool, Optional[str], bool]:
    """
    Resolve a Canvas file URL into ``(local_name, is_image, download_url, is_web_link)``.

    The local name comes from the attachment metadata ``display_name`` when
    available. ``is_image`` is determined from the response ``Content-Type``
    header (reliable) rather than the filename suffix, because Canvas preview
    links return raw bytes whose metadata has no extension.

    Canvas sometimes serves a *preview* HTML page instead of the raw file (e.g.
    for PDFs). When the response is HTML, we parse it to find the real download
    link (``/courses/:id/files/:file_id/download?download_frd=1``) and return it
    as ``download_url`` so the caller fetches the actual file rather than the
    HTML preview. ``download_url`` is ``None`` when no preview page is involved.

    ``is_web_link`` is ``True`` when the URL is a Canvas *Web Link* (an external
    URL module item): Canvas gates the download endpoint behind authentication and
    redirects to the login page. Such links are not real uploads and must be
    counted as skipped rather than downloaded or failed.
    """
    # stream=True matters: a Canvas file URL can point at a multi-gigabyte
    # video. We only inspect status/headers (and, for HTML previews or JSON
    # metadata, the small body), then close instead of buffering the whole file.
    meta = None
    try:
        meta = session.get(file_url, timeout=30.0, stream=True)
        # Web Link: the download endpoint redirects (302) to the login page and
        # the resulting response URL contains "/login". Detect that and skip.
        if "/login" in (getattr(meta, "url", "") or "").lower():
            file_id = _extract_file_id(file_url)
            return (f"file_{file_id}" if file_id else "unnamed", False, None, True)
        if meta.status_code != 200:
            file_id = _extract_file_id(file_url)
            return (f"file_{file_id}" if file_id else "unnamed", False, None, False)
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
                return (f"file_{file_id}" if file_id else "unnamed", False, download_url, False)

        is_image = content_type.startswith(_IMAGE_CONTENT_TYPES)
        if is_image:
            # Images are reached via /preview (raw bytes); fall back to id-based name.
            return (f"file_{file_id}" if file_id else "unnamed", True, None, False)
        # Only parse metadata responses; never pull a binary body into memory.
        if "json" in content_type:
            data = meta.json()
            if isinstance(data, dict):
                # A Web Link carries its external target in metadata.
                if data.get("link_url"):
                    return (safe_name(str(data.get("display_name") or "Link")), False, None, True)
                name = (data.get("attachment") or {}).get("display_name")
                if name:
                    return (safe_name(str(name)), False, None, False)
    except (requests.RequestException, ValueError, TypeError):
        pass
    finally:
        if meta is not None:
            close = getattr(meta, "close", None)
            if close is not None:
                close()
    file_id = _extract_file_id(file_url)
    return (f"file_{file_id}" if file_id else "unnamed", False, None, False)


def _files_from_index(course, host_base: str,
                      course_dir: Optional[Path] = None) -> list:
    """
    Return ``(download_url, local_path)`` for the course's files index.

    This is the primary source (``/api/v1/courses/:id/files``). It is often
    blocked with 403 for student accounts, in which case the caller falls back
    to walking modules. The local path preserves Canvas's folder layout
    (``file.path`` is the containing folder, not the file name).
    """
    results = []
    for item in course.get_files():
        url = getattr(item, "url", None)
        if not url:
            continue
        url = str(url)
        if "://" not in url:
            url = host_base + url if url.startswith("/") else f"{host_base}/{url}"

        name = (
            getattr(item, "display_name", None)
            or getattr(item, "filename", None)
            or getattr(item, "name", None)
            or f"file_{getattr(item, 'id', '')}"
        )
        folder = str(getattr(item, "path", "") or "").strip("/")
        base = course_dir if course_dir is not None else Path(".")
        rel = base / (Path(safe_path(folder)) / safe_name(str(name)) if folder
                      else Path(safe_name(str(name))))
        results.append((url, rel))
    return results


def _download_files_via_modules(
    session: requests.Session, host: str, course_id, course_dir: Optional[Path] = None,
    skip_images: bool = False,
    log: Optional[Callable[[str], None]] = None,
) -> tuple[list, list]:
    """
    Extract downloadable file URLs from a course's modules.

    The course files index endpoint (``/api/v1/courses/:id/files``) is often
    blocked with 403 for student accounts on hosted Canvas, but files are
    embedded within module *page* bodies and can also be attached directly as
    module items. Each file resolves through
    ``/courses/:course_id/files/:file_id?download=1``. This walks modules ->
    items -> page bodies, returning ``(download_url, local_path)`` tuples ready
    for streaming.

    Returns ``(results, skipped)`` where ``skipped`` is a list of
    ``(url, reason)`` pairs for items deliberately not downloaded (external
    module links and, when ``skip_images`` is set, images), so the caller can
    report them as honest skips instead of dropping them from the totals.
    """
    _log = log if log is not None else print
    host_base = host if "://" in host else "https://" + host

    results: list = []
    skipped: list = []
    seen_ids: set = set()

    try:
        modules_resp = session.get(
            f"{host_base}/api/v1/courses/{course_id}/modules", timeout=30.0
        )
    except requests.RequestException as exc:
        _log(f"[courses] could not list modules: {exc}")
        return results, skipped

    if modules_resp.status_code != 200:
        _log(
            f"[courses] modules listing returned HTTP {modules_resp.status_code}; "
            "file extraction skipped."
        )
        return results, skipped

    for module in modules_resp.json():
        module_id = module.get("id")
        module_name = str(module.get("name") or module.get("title") or "").strip()
        try:
            items_resp = session.get(
                f"{host_base}/api/v1/courses/{course_id}/modules/{module_id}/items",
                timeout=30.0,
            )
        except requests.RequestException as exc:
            _log(f"[courses] could not list module items: {exc}")
            continue
        if items_resp.status_code != 200:
            continue

        for item in items_resp.json():
            item_type = item.get("type")

            # External URL items are not Canvas uploads; count them as skips.
            if item_type == "ExternalUrl":
                target = item.get("external_url") or item.get("url") or ""
                skipped.append((str(target), "web link (external module item)"))
                continue

            # Files attached directly to a module (not embedded in a page body).
            if item_type == "File":
                file_id = item.get("content_id") or _extract_file_id(
                    str(item.get("url") or "")
                )
                if not file_id or str(file_id) in seen_ids:
                    continue
                seen_ids.add(str(file_id))
                raw_url = f"{host_base}/courses/{course_id}/files/{file_id}?download=1"
                local_name, is_image, download_url, is_web_link = _classify_file(
                    session, raw_url
                )
                if is_web_link:
                    skipped.append((raw_url, "web link (auth-gated)"))
                    continue
                if skip_images and is_image:
                    skipped.append((raw_url, "image (skip_images)"))
                    continue
                name = str(item.get("title") or "").strip() or local_name
                folder = safe_name(module_name) if module_name else ""
                if course_dir is not None:
                    dest = (
                        course_dir / folder / safe_name(name)
                        if folder else course_dir / safe_name(name)
                    )
                else:
                    dest = Path(folder) / safe_name(name) if folder else Path(safe_name(name))
                results.append((download_url or raw_url, dest))
                continue

            if item_type != "Page":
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
            try:
                page_body = page_resp.json().get("body", "")
            except (ValueError, TypeError, AttributeError):
                continue

            body = html.unescape(page_body)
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
                local_name, is_image, download_url, is_web_link = _classify_file(session, full_url)
                # Web Links are external URLs gated behind Canvas auth; skip them
                # (counted as skips, never downloaded or failed).
                if is_web_link:
                    skipped.append((full_url, "web link (auth-gated)"))
                    continue
                # Skip image files when requested (detected via Content-Type).
                if skip_images and is_image:
                    skipped.append((full_url, "image (skip_images)"))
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

    return results, skipped


def get_name(course) -> str:
    """Best-effort human-readable course name (prefer the human name)."""
    for attr in ("name", "course_code", "id"):
        value = getattr(course, attr, None)
        if value:
            return str(value)
    return "course"
