"""
downloader.py - Command-line entrypoint for the Canvas course archiver.

Commands
--------
  list       List enrolled courses (id, name, course code).
  download   Archive all courses using config.json.
  course     Archive a single course by ID.
  login      Force a fresh browser login (refresh cookies).
  verify     Verify the stored session against /api/v1/users/self.
  logout     Clear stored credentials.

Usage
-----
  python downloader.py list
  python downloader.py download
  python downloader.py course <course_id>
  python downloader.py login
  python downloader.py verify
  python downloader.py logout
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from auth import (authenticate, clear_credentials, load_credentials,
                  session_cookie)
from courses import download_course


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
    return {
        "canvas_host": str(raw.get("canvas_host", "")).rstrip("/"),
        "username": raw.get("username", ""),
        "output_dir": str(raw.get("output_dir", "~/canvas-archive")),
        "download_files": bool(raw.get("download_files", True)),
        "download_pages": bool(raw.get("download_pages", True)),
        "download_syllabus": bool(raw.get("download_syllabus", True)),
        "skip_images": bool(raw.get("skip_images", False)),
        "concurrency": int(raw.get("concurrency", 5)),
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
    from client import CanvasClient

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


def cmd_download(config: dict) -> int:
    from client import CanvasClient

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
                course, client.session, config["canvas_host"], out_root, get_config, flags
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


def cmd_course(config: dict, course_id: int) -> int:
    """
    Archive a single course by ID.

    Useful for testing or re-archiving one course without re-downloading everything.
    """
    from client import CanvasClient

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
            course, client.session, config["canvas_host"], out_root, get_config, flags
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
    from auth import build_session

    creds = load_credentials_for(config, "verify")
    if creds is None:
        return 1
    session = build_session(config["canvas_host"], creds)
    from auth import verify_session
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
    parser = argparse.ArgumentParser(description="Canvas course archiver.")
    parser.add_argument(
        "--config",
        default="config.json",
        help="Path to config.json (default: config.json in the current directory).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="List enrolled courses.")
    sub.add_parser("download", help="Archive all courses.")
    course_p = sub.add_parser("course", help="Archive a single course by ID.")
    course_p.add_argument("course_id", help="Canvas course ID to archive.", type=int)
    sub.add_parser("login", help="Force a fresh browser login.")
    sub.add_parser("verify", help="Verify the stored session.")
    sub.add_parser("logout", help="Clear stored credentials.")
    return parser


def main(argv: Optional[list] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    base = Path(__file__).resolve().parent
    config_path = base / args.config
    if not config_path.exists():
        # Fall back to cwd if not next to the script.
        config_path = Path.cwd() / args.config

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
        "download": cmd_download,
        "login": cmd_login,
        "verify": cmd_verify,
        "logout": cmd_logout,
    }
    if args.command == "course":
        return cmd_course(config, args.course_id)
    return dispatch[args.command](config)


if __name__ == "__main__":
    raise SystemExit(main())
