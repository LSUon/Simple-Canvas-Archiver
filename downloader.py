"""
downloader.py - Command-line entrypoint for the Canvas course archiver.

Commands
--------
  list       List enrolled courses (id, name, course code).
  download   Archive all courses using config.json.
  login      Force a fresh browser login (refresh cookies).
  verify     Verify the stored session against /api/v1/users/self.
  logout     Clear stored credentials.

Usage
-----
  python downloader.py list
  python downloader.py download
  python downloader.py login
  python downloader.py verify
  python downloader.py logout
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from auth import (clear_credentials, load_credentials, persist_credentials,
                  authenticate)
from courses import download_course


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

def load_config(base: Path) -> dict:
    config_path = base / "config.json"
    if not config_path.exists():
        raise SystemExit(f"[config] {config_path} not found; copy config.json.example.")
    try:
        return json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"[config] invalid config.json: {exc}")


def resolve_config(raw: dict) -> dict:
    """Apply sensible defaults over the user-provided config."""
    return {
        "canvas_host": str(raw.get("canvas_host", "")).rstrip("/"),
        "username": raw.get("username", ""),
        "output_dir": str(raw.get("output_dir", "~/canvas-archive")),
        "download_files": bool(raw.get("download_files", True)),
        "download_pages": bool(raw.get("download_pages", True)),
        "download_syllabus": bool(raw.get("download_syllabus", True)),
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

    creds = load_credentials()
    if not creds or not creds.get("canvas_session"):
        print("[list] no stored credentials; run 'python downloader.py login' first.")
        return 1

    client = CanvasClient(
        config["canvas_host"],
        {"canvas_session": creds.get("canvas_session", "")},
        config["connect_timeout"],
        config["read_timeout"],
    )
    courses = client.list_courses()
    if not courses:
        print("[list] no enrolled courses found.")
        return 0

    print(f"Courses ({len(courses)}):")
    for course_id, name, code in courses:
        print(f"  {course_id:<6} | {code:<18} | {name}")
    return 0


def cmd_download(config: dict) -> int:
    from client import CanvasClient

    creds = load_credentials()
    if not creds or not creds.get("canvas_session"):
        print("[download] no stored credentials; run 'python downloader.py login' first.")
        return 1

    out_root = Path(config["output_dir"]).expanduser()
    out_root.mkdir(parents=True, exist_ok=True)

    client = CanvasClient(
        config["canvas_host"],
        {"canvas_session": creds.get("canvas_session", "")},
        config["connect_timeout"],
        config["read_timeout"],
    )

    courses = client.get_courses_full()
    if not courses:
        print("[download] no enrolled courses found.")
        return 0

    print(f"[download] archiving {len(courses)} course(s) into {out_root}")
    flags = {
        "download_files": config["download_files"],
        "download_pages": config["download_pages"],
        "download_syllabus": config["download_syllabus"],
    }
    get_config = lambda: config  # noqa: E731

    total_files = total_pages = total_skipped = 0
    for course in courses:
        try:
            summary = download_course(
                course, client.session, config["canvas_host"], out_root, get_config, flags
            )
            total_files += summary["files"]
            total_pages += summary["pages"]
            total_skipped += summary["skipped"]
            print(
                f"  - {summary['course']}: "
                f"{summary['files']} files, {summary['pages']} pages, {summary['skipped']} skipped"
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[download] failed to course {getattr(course, 'id', '?')}: {exc}")

    print(f"[download] complete: {total_files} files, {total_pages} pages, {total_skipped} skipped.")
    return 0


def cmd_login(config: dict) -> int:
    host = config["canvas_host"]
    if not host:
        print("[login] canvas_host is not set in config.json.")
        return 1
    output_dir = str(config.get("output_dir", "~/canvas-archive"))
    creds = authenticate(
        host,
        config.get("username"),
        config["browser_headless"],
        config["login_timeout"],
        Path(output_dir).expanduser(),
    )
    persist_credentials(creds)
    print("[login] done.")
    return 0


def cmd_verify(config: dict) -> int:
    from auth import build_session

    creds = load_credentials()
    if not creds or not creds.get("canvas_session"):
        print("[verify] no stored credentials.")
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
    if not config_path.exists():
        return SystemExit(f"[config] {args.config} not found.")

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    config = resolve_config(raw)

    dispatch = {
        "list": cmd_list,
        "download": cmd_download,
        "login": cmd_login,
        "verify": cmd_verify,
        "logout": cmd_logout,
    }
    return dispatch[args.command](config)


if __name__ == "__main__":
    raise SystemExit(main())
