"""
downloader.py - Command-line entrypoint for the Canvas course archiver.

Commands
--------
  list       List enrolled courses (id, name, course code).
  download   Archive all courses using config.json.
  tui        Archive all courses with a live progress dashboard (course bar,
             per-course counts, totals, failure tail). Use --verbose for detail.
  course     Archive a single course by ID.
  login      Force a fresh browser login (refresh cookies).
  verify     Verify the stored session against /api/v1/users/self.
  logout     Clear stored credentials.

Usage
-----
  python downloader.py list
  python downloader.py download [--verbose]
  python downloader.py tui [--verbose]
  python downloader.py course <course_id>
  python downloader.py login
  python downloader.py verify
  python downloader.py logout
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from collections import deque
from pathlib import Path
from typing import List, Optional, Tuple

from . import __version__
from .auth import (authenticate, clear_credentials, load_credentials,
                   session_cookie)
from .courses import download_course


# --------------------------------------------------------------------------- #
# Pretty TUI helpers
# --------------------------------------------------------------------------- #

def _c(code: int, s: str) -> str:
    """ANSI color wrap; no-op when stdout is not a TTY (e.g. piped logs)."""
    return f"\033[{code}m{s}\033[0m" if sys.stdout.isatty() else str(s)

def _GREEN(s: str) -> str:   # downloaded / ok
    return _c(32, s)


def _RED(s: str) -> str:     # failed
    return _c(31, s)


def _YELLOW(s: str) -> str:  # skipped
    return _c(33, s)


def _CYAN(s: str) -> str:    # accents
    return _c(36, s)


def _BOLD(s: str) -> str:    # headers
    return _c(1, s)


_UNSAFE_TERMINAL = re.compile(r"[\x00-\x1f\x7f\x9b]")


def _clean(text: object) -> str:
    """Make untrusted text safe to paint: one line, no control/escape codes."""
    text = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return _UNSAFE_TERMINAL.sub("", text)


def _latest_course(courses) -> Optional[Tuple[str, str]]:
    """Return ``(name, updated_at)`` for the most recently updated course."""
    best_name, best_at = None, ""
    for course in courses:
        updated_at = str(getattr(course, "updated_at", "") or "")
        if updated_at and updated_at > best_at:
            best_name, best_at = str(getattr(course, "name", "?")), updated_at
    return (best_name, best_at) if best_name else None


def _fmt_duration(seconds: float) -> str:
    """Format an elapsed duration as ``mm:ss`` (or ``h:mm:ss`` past an hour)."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _truncate(text: str, width: int) -> str:
    """Sanitize and hard-truncate a single line so it can never wrap."""
    text = _clean(text)
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: max(0, width - 1)] + "…"


def _bar(fraction: float, width: int) -> str:
    """Render a fixed-width unicode progress bar."""
    fraction = max(0.0, min(1.0, fraction))
    filled = int(round(fraction * width))
    return "█" * filled + "░" * (width - filled)


_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


class _Dashboard:
    """
    A live, self-redrawing progress dashboard for ``cmd_tui``.

    The dashboard owns a fixed block of terminal lines and redraws it in place
    on every state change (throttled), so progress never scrolls off the screen.
    It deliberately does *not* claim a fake per-course percentage: the only
    honest denominator available up front is the number of courses, so the bar
    tracks completed courses while the current course shows a spinner plus live
    item counts. On a non-TTY (piped output) it degrades to plain lines.
    """

    _MIN_PAINT_INTERVAL = 0.05  # seconds between redraws
    _MAX_FAILURES_SHOWN = 50    # cap the final failure dump

    def __init__(self, host: str, out_root: Path, courses: list,
                 verbose: bool = False, stream=None):
        self.stream = stream if stream is not None else sys.stdout
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self.verbose = verbose
        self.color = (
            self.tty
            and os.environ.get("NO_COLOR") is None
            and os.environ.get("TERM", "") != "dumb"
        )
        self.host = str(host)
        self.out_root = str(out_root)
        self.course_total = len(courses)
        self.course_done = 0
        self.current_index = 0
        self.current = ""
        self.course_counts = {"files": 0, "pages": 0, "skipped": 0, "failed": 0}
        self.counts = {"files": 0, "pages": 0, "skipped": 0, "failed": 0}
        self.failures: List[Tuple[str, Optional[str], str]] = []
        self.logs: deque = deque(maxlen=20)
        self.latest = _latest_course(courses)
        self.complete = False
        self._started = time.monotonic()
        self._lines_drawn = 0
        self._frame = 0
        self._last_paint = 0.0

    # -- output primitives ------------------------------------------------- #

    def _w(self, code: int, s: str) -> str:
        return f"\x1b[{code}m{s}\x1b[0m" if self.color else str(s)

    def _write(self, text: str) -> None:
        self.stream.write(text)
        self.stream.flush()

    # -- lifecycle --------------------------------------------------------- #

    def header(self) -> None:
        if self.tty:
            self._paint(force=True)
        else:
            self._write(
                f"Canvas Archive · tui   {self.host}   "
                f"{self.course_total} courses -> {self.out_root}\n"
            )

    def start_course(self, index: int, name: str) -> None:
        self.current_index = index
        self.current = name
        self.course_counts = {"files": 0, "pages": 0, "skipped": 0, "failed": 0}
        if self.tty:
            self._paint(force=True)
        else:
            self._write(f"[{index}/{self.course_total}] {name}\n")

    def log(self, message: str) -> None:
        """Accept engine log lines (may be called from worker threads)."""
        message = str(message).strip()
        if not message:
            return
        if self.tty:
            self.logs.append(message)
        else:
            self._write(f"  {message}\n")

    def event(self, kind: str, **details) -> None:
        """Consume a ``download_course`` progress event."""
        item = "pages" if details.get("item") == "page" else "files"
        force = False
        if kind == "downloaded":
            self.counts[item] += 1
            self.course_counts[item] += 1
        elif kind == "skipped":
            self.counts["skipped"] += 1
            self.course_counts["skipped"] += 1
        elif kind == "failed":
            self.counts["failed"] += 1
            self.course_counts["failed"] += 1
            self.failures.append(
                (self.current, details.get("url"), str(details.get("reason", "")))
            )
            force = True

        if self.tty:
            self._paint(force=force)
        elif self.verbose and kind != "downloaded":
            target = details.get("url") or "(course-level)"
            self._write(f"  {kind}: {target} — {details.get('reason', '')}\n")

    def course_error(self, name: str, exc: Exception) -> None:
        """Record a course-level exception as one failure for that course."""
        self.counts["failed"] += 1
        self.course_counts["failed"] += 1
        self.failures.append((name, None, f"course-level: {exc}"))
        self.log(f"[courses] course {name} aborted: {exc}")
        if self.tty:
            self._paint(force=True)

    def finish_course(self, summary: dict, name: str) -> None:
        self.course_done += 1
        summary = summary or {}
        if not self.tty:
            self._write(
                f"  done: {summary.get('files', 0)} files, "
                f"{summary.get('pages', 0)} pages, "
                f"{summary.get('skipped', 0)} skipped, "
                f"{summary.get('failed', 0)} failed\n"
            )
        if self.tty:
            self._paint(force=True)

    def finish(self, interrupted: bool = False) -> int:
        self.complete = True
        self.current = "interrupted" if interrupted else "complete"
        if self.tty:
            self._paint(force=True)
            self._write("\n")
            self._lines_drawn = 0

        c = self.counts
        verb = "interrupted" if interrupted else "complete"
        lines = [
            self._w(1, f"[tui] {verb}") + " — "
            + self._w(32, f"{c['files']} files") + ", "
            + self._w(32, f"{c['pages']} pages") + ", "
            + self._w(33, f"{c['skipped']} skipped") + ", "
            + self._w(31, f"{c['failed']} failed")
        ]
        if self.latest:
            name, updated_at = self.latest
            lines.append(
                f"  {self._w(36, 'latest:')} {_clean(name)}"
                + (f"  {self._w(33, _clean(updated_at))}" if updated_at else "")
            )
        if self.failures:
            lines.append("")
            lines.append(self._w(1, f"failures ({len(self.failures)}):"))
            shown = self.failures[: self._MAX_FAILURES_SHOWN]
            for course, url, reason in shown:
                target = url or "(course-level)"
                lines.append(
                    f"  {self._w(31, '✗')} {_clean(course)} -> "
                    f"{_clean(target)}: {_clean(reason)}"
                )
            remaining = len(self.failures) - len(shown)
            if remaining:
                lines.append(f"  … and {remaining} more (rerun with --verbose for detail)")
        self._write("\n".join(lines) + "\n")
        if interrupted:
            return 130
        return 1 if self.failures else 0

    # -- rendering --------------------------------------------------------- #

    def _paint(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_paint < self._MIN_PAINT_INTERVAL:
            return
        self._last_paint = now
        self._frame += 1
        self._draw(self._render())

    def _render(self) -> List[str]:
        cols = shutil.get_terminal_size((100, 24)).columns
        limit = max(20, cols - 1)

        frac = self.course_done / self.course_total if self.course_total else 0.0
        elapsed = _fmt_duration(time.monotonic() - self._started)
        bar_suffix = f" {self.course_done}/{self.course_total} courses   {elapsed}"
        width = max(8, min(44, limit - 4 - len(bar_suffix)))
        processed = sum(self.counts.values())
        rate = processed / max(1e-9, time.monotonic() - self._started)

        cc = self.course_counts
        tc = self.counts
        if self.complete:
            glyph = "✔" if self.current == "complete" else "!"
            current_line = (
                f"  {glyph} {self.current}   "
                f"{self.course_done}/{self.course_total} courses"
            )
        else:
            spinner = _SPINNER[self._frame % len(_SPINNER)]
            current_line = (
                f"  {spinner} ({self.current_index}/{self.course_total}) "
                f"{self.current}   {cc['files']} files · {cc['pages']} pages · "
                f"{cc['skipped']} skipped · {cc['failed']} failed"
            )

        # (text, ANSI code or None); colour is applied after truncation so an
        # escape sequence can never be split and lines can never wrap.
        rows: List[Tuple[str, Optional[int]]] = [
            (f"Canvas Archive · tui   {self.host}", 1),
            (f"{self.course_total} courses -> {self.out_root}", None),
            (f"  [{_bar(frac, width)}]{bar_suffix}", None),
            (current_line, 31 if cc["failed"] and not self.complete else 36),
            (
                f"  totals: {tc['files']} files · {tc['pages']} pages · "
                f"{tc['skipped']} skipped · {tc['failed']} failed   "
                f"({tc['files']}f {tc['pages']}p {tc['skipped']}s "
                f"{tc['failed']}x · {rate:.1f}/s)",
                None,
            ),
        ]

        if self.latest:
            name, updated_at = self.latest
            rows.append((
                f"  latest: {name}" + (f"  ({updated_at})" if updated_at else ""),
                33,
            ))

        for course, url, reason in self.failures[-3:]:
            target = url or "(course-level)"
            rows.append((f"  ✗ {course} -> {target}: {reason}", 31))
        if self.verbose:
            for message in list(self.logs)[-2:]:
                rows.append((f"  · {message}", 2))

        lines = []
        for text, code in rows:
            text = _truncate(text, limit)
            lines.append(self._w(code, text) if code is not None else text)
        return lines

    def _draw(self, lines: List[str]) -> None:
        out = []
        if self._lines_drawn:
            # Move to the start of the previously drawn block and erase it.
            out.append(f"\x1b[{self._lines_drawn}A\r\x1b[J")
        out.append("".join(line + "\n" for line in lines))
        self._write("".join(out))
        self._lines_drawn = len(lines)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_config(config_path: Path) -> Optional[dict]:
    """Read and validate the JSON config, or return ``None`` after printing."""
    if not config_path.exists():
        print(f"[config] {config_path} not found; copy config.json.example.")
        return None
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[config] invalid {config_path}: {exc}")
        return None
    if not isinstance(raw, dict):
        print(f"[config] {config_path} must contain a JSON object.")
        return None
    return raw


def load_credentials_for(config: dict, command: str) -> Optional[dict]:
    """Load credentials and ensure they belong to the configured Canvas host."""
    creds = load_credentials()
    if not creds:
        print(f"[{command}] no usable stored credentials; run 'python downloader.py login' first.")
        return None

    expected = config["canvas_host"].rstrip("/")
    stored = str(creds.get("canvas_host") or "").rstrip("/")
    if not expected:
        print(f"[{command}] canvas_host is not set in config.json.")
        return None
    if not stored or stored.lower() != expected.lower():
        print(
            f"[{command}] stored credentials are for {stored or 'an unknown host'}, "
            f"not {expected}; run 'python downloader.py login' again."
        )
        return None
    return creds


def credentials_to_cookies(creds: dict) -> dict:
    """Return the cookie store to inject into a CanvasClient."""
    cookies = creds.get("all_cookies")
    if isinstance(cookies, dict) and cookies:
        return dict(cookies)
    picked = session_cookie(creds)
    return {picked[0]: picked[1]} if picked else {}


def resolve_config(raw: dict) -> dict:
    """Apply sensible defaults over the user-provided config."""
    host = str(raw.get("canvas_host", "")).strip().rstrip("/")
    # Accept a bare host ("canvas.example.edu") as well as a full URL; Playwright
    # and requests both need a scheme to resolve the host.
    if host and "://" not in host:
        host = "https://" + host
    return {
        "canvas_host": host,
        "username": raw.get("username", ""),
        "output_dir": str(raw.get("output_dir", "~/canvas-archive")),
        "download_files": bool(raw.get("download_files", True)),
        "download_pages": bool(raw.get("download_pages", True)),
        "download_syllabus": bool(raw.get("download_syllabus", True)),
        "skip_images": bool(raw.get("skip_images", False)),
        "concurrency": max(1, min(int(raw.get("concurrency", 5)), 15)),
        "browser_headless": bool(raw.get("browser_headless", False)),
        "login_timeout": int(raw.get("login_timeout", 600)),
        "connect_timeout": float(raw.get("connect_timeout", 15.0)),
        "read_timeout": float(raw.get("read_timeout", 60.0)),
        "max_backoff": float(raw.get("max_backoff", 120.0)),
    }


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_list(config: dict) -> int:
    from .client import CanvasClient

    creds = load_credentials_for(config, "list")
    if creds is None:
        return 1

    client = CanvasClient(
        config["canvas_host"],
        credentials_to_cookies(creds),
        config["connect_timeout"],
        config["read_timeout"],
    )
    try:
        courses = client.list_courses()
    except Exception as exc:  # noqa: BLE001 - surface API failures to the shell
        print(f"[list] Canvas API request failed: {exc}")
        return 1
    if not courses:
        print("[list] no enrolled courses found.")
        return 0

    print(f"Courses ({len(courses)}):")
    for course_id, name, code in courses:
        print(f"  {course_id:<6} | {code:<18} | {name}")
    return 0


def cmd_download(config: dict, verbose: bool = False) -> int:
    from .client import CanvasClient

    creds = load_credentials_for(config, "download")
    if creds is None:
        return 1

    out_root = Path(config["output_dir"]).expanduser()
    out_root.mkdir(parents=True, exist_ok=True)

    client = CanvasClient(
        config["canvas_host"],
        credentials_to_cookies(creds),
        config["connect_timeout"],
        config["read_timeout"],
    )

    try:
        courses = client.get_courses_full()
    except Exception as exc:  # noqa: BLE001 - surface API failures to the shell
        print(f"[download] could not list courses: {exc}")
        return 1
    if not courses:
        print("[download] no enrolled courses found.")
        return 0

    print(f"[download] archiving {len(courses)} course(s) into {out_root}")
    flags = {
        "download_files": config["download_files"],
        "download_pages": config["download_pages"],
        "download_syllabus": config["download_syllabus"],
        "skip_images": config["skip_images"],
    }
    get_config = lambda: config  # noqa: E731

    total_files = total_pages = total_skipped = total_failed = 0
    failed_courses = 0
    for course in courses:
        try:
            summary = download_course(
                course, client.session, config["canvas_host"], out_root,
                get_config, flags, verbose=verbose,
            )
            total_files += summary["files"]
            total_pages += summary["pages"]
            total_skipped += summary["skipped"]
            total_failed += summary["failed"]
            print(
                f"  - {summary['course']}: "
                f"{summary['files']} files, {summary['pages']} pages, "
                f"{summary['skipped']} skipped, {summary['failed']} failed"
            )
        except Exception as exc:  # noqa: BLE001
            failed_courses += 1
            print(f"[download] failed to course {getattr(course, 'id', '?')}: {exc}")

    print(
        f"[download] complete: {total_files} files, {total_pages} pages, "
        f"{total_skipped} skipped, {total_failed} failed."
    )
    if failed_courses or total_failed:
        print(f"[download] {failed_courses} course(s) aborted; archive may be incomplete.")
        return 1
    return 0


def cmd_tui(config: dict, verbose: bool = False) -> int:
    """
    Pretty, in-place TUI wrapper around the download engine.

    Shows a live dashboard pinned to the bottom of the terminal: a course
    progress bar with elapsed time, the current course (spinner + per-course
    item counts), running totals with throughput, the most recently updated
    course, and a rolling tail of failures. All engine output is routed through
    the dashboard so nothing can corrupt the redraw. On a non-TTY the same
    information is emitted as plain lines. Exit code is non-zero only on
    genuine failures (or 130 if interrupted).
    """
    from .client import CanvasClient

    creds = load_credentials_for(config, "tui")
    if creds is None:
        return 1

    out_root = Path(config["output_dir"]).expanduser()
    out_root.mkdir(parents=True, exist_ok=True)

    client = CanvasClient(
        config["canvas_host"],
        credentials_to_cookies(creds),
        config["connect_timeout"],
        config["read_timeout"],
    )

    if sys.stdout.isatty():
        print(_BOLD("[tui]") + " loading courses…")
    try:
        courses = client.get_courses_full()
    except Exception as exc:  # noqa: BLE001 - surface API failures to the shell
        print(f"[tui] could not list courses: {exc}")
        return 1
    if not courses:
        print("[tui] no enrolled courses found.")
        return 0

    dashboard = _Dashboard(
        config["canvas_host"], out_root, courses, verbose=verbose
    )
    dashboard.header()

    flags = {
        "download_files": config["download_files"],
        "download_pages": config["download_pages"],
        "download_syllabus": config["download_syllabus"],
        "skip_images": config["skip_images"],
    }
    get_config = lambda: config  # noqa: E731

    interrupted = False
    try:
        for index, course in enumerate(courses, 1):
            course_name = str(getattr(course, "name", "?") or "?")
            dashboard.start_course(index, course_name)
            try:
                summary = download_course(
                    course, client.session, config["canvas_host"], out_root,
                    get_config, flags, on_event=dashboard.event,
                    verbose=verbose, log=dashboard.log,
                )
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad course shouldn't abort the run
                dashboard.course_error(course_name, exc)
                summary = {"files": 0, "pages": 0, "skipped": 0, "failed": 1}
            dashboard.finish_course(summary, course_name)
    except KeyboardInterrupt:
        interrupted = True

    return dashboard.finish(interrupted=interrupted)


def cmd_course(config: dict, course_id: int, verbose: bool = False) -> int:
    """
    Archive a single course by ID.

    Useful for testing or re-archiving one course without re-downloading everything.
    """
    from .client import CanvasClient

    creds = load_credentials_for(config, "course")
    if creds is None:
        return 1

    out_root = Path(config["output_dir"]).expanduser()
    out_root.mkdir(parents=True, exist_ok=True)

    client = CanvasClient(
        config["canvas_host"],
        credentials_to_cookies(creds),
        config["connect_timeout"],
        config["read_timeout"],
    )

    try:
        course = client.canvas.get_course(course_id)
    except Exception as exc:  # noqa: BLE001 - surface API failures to the shell
        print(f"[course] could not load course {course_id}: {exc}")
        return 1

    # Record that the syllabus field was actually loaded (mirrors get_courses_full).
    setattr(course, "_syllabus_loaded", True)

    flags = {
        "download_files": config["download_files"],
        "download_pages": config["download_pages"],
        "download_syllabus": config["download_syllabus"],
        "skip_images": config["skip_images"],
    }
    get_config = lambda: config  # noqa: E731

    try:
        summary = download_course(
            course, client.session, config["canvas_host"], out_root, get_config, flags,
            verbose=verbose,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[course] failed to download course {course_id}: {exc}")
        return 1

    print(
        f"[course] {summary['course']}: "
        f"{summary['files']} files, {summary['pages']} pages, "
        f"{summary['skipped']} skipped, {summary['failed']} failed"
    )
    if summary["failed"]:
        print(f"[course] course {course_id} archive may be incomplete ({summary['failed']} failures).")
        return 1
    return 0


def cmd_login(config: dict) -> int:
    host = config["canvas_host"]
    if not host:
        print("[login] canvas_host is not set in config.json.")
        return 1
    output_dir = str(config.get("output_dir", "~/canvas-archive"))
    try:
        authenticate(
            host,
            config.get("username"),
            config["browser_headless"],
            config["login_timeout"],
            Path(output_dir).expanduser(),
        )
    except RuntimeError as exc:
        print(f"[login] {exc}")
        return 1
    print("[login] done.")
    return 0


def cmd_verify(config: dict) -> int:
    from .auth import build_session

    creds = load_credentials_for(config, "verify")
    if creds is None:
        return 1
    session = build_session(config["canvas_host"], creds)
    from .auth import verify_session
    user = verify_session(session, config["canvas_host"])
    if user is None:
        print("[verify] session INVALID or expired; run 'python downloader.py login'.")
        return 1
    print(f"[verify] session valid as {user.get('login_id') or user.get('name')}.")
    return 0


def cmd_logout(_: dict) -> int:
    if clear_credentials():
        print("[logout] stored credentials removed.")
    else:
        print("[logout] no stored credentials to remove.")
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="canvas-downloader",
        description="Archive your Canvas courses from the command line.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to config.json (default: config.json in the current directory).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List enrolled courses.")
    download_p = sub.add_parser("download", help="Archive all courses.")
    download_p.add_argument(
        "--verbose", "-v", action="store_true", help="Also print per-file skip/failure details."
    )
    course_p = sub.add_parser("course", help="Archive a single course by ID.")
    course_p.add_argument("course_id", help="Canvas course ID to archive.", type=int)
    course_p.add_argument(
        "--verbose", "-v", action="store_true", help="Also print per-file skip/failure details."
    )
    tui_p = sub.add_parser("tui", help="Archive all courses with a pretty progress TUI.")
    tui_p.add_argument(
        "--verbose", "-v", action="store_true", help="Also print per-file skip/failure details."
    )
    sub.add_parser("login", help="Force a fresh browser login.")
    sub.add_parser("verify", help="Verify the stored session.")
    sub.add_parser("logout", help="Clear stored credentials.")
    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    if not config_path.is_absolute():
        # Prefer the current directory (documented behaviour), then fall back to
        # the repository root so `python downloader.py` works from anywhere.
        cwd_candidate = Path.cwd() / args.config
        config_path = (
            cwd_candidate if cwd_candidate.exists()
            else Path(__file__).resolve().parent.parent / args.config
        )

    raw = load_config(config_path)
    if raw is None:
        return 2
    try:
        config = resolve_config(raw)
    except (TypeError, ValueError) as exc:
        print(f"[config] invalid value in {config_path}: {exc}")
        return 2

    dispatch = {
        "list": cmd_list,
        "login": cmd_login,
        "verify": cmd_verify,
        "logout": cmd_logout,
    }
    if args.command == "download":
        return cmd_download(config, verbose=args.verbose)
    if args.command == "course":
        return cmd_course(config, args.course_id, verbose=args.verbose)
    if args.command == "tui":
        return cmd_tui(config, verbose=args.verbose)
    return dispatch[args.command](config)


if __name__ == "__main__":
    raise SystemExit(main())
