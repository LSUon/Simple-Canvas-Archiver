"""
test_tui.py - Behavioural tests for the `tui` command.

Verifies the live dashboard:
  * draws on a TTY (ANSI redraws, unfilled bar while in progress),
  * never claims 100% before any course is done,
  * shows running totals / latest course / failures,
  * returns a non-zero exit code only on genuine failures,
  * degrades to plain, ANSI-free lines on a non-TTY.
"""
import io
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from canvas_downloader import downloader


class TTY(io.StringIO):
    def isatty(self):
        return True


class FakeCourse:
    def __init__(self, name, updated_at):
        self.name = name
        self.updated_at = updated_at


COURSES = [
    FakeCourse("Good Course", "2026-01-01T00:00:00Z"),
    FakeCourse("Failing Course", "2026-06-01T00:00:00Z"),
]


def fake_download_course(course, *args, on_event=None, verbose=False, log=None, **kwargs):
    if log is not None:
        log(f"[courses] processing {course.name}")
    kinds = [
        ("downloaded", {"item": "file"}),
        ("downloaded", {"item": "page"}),
        ("skipped", {"reason": "web link (auth-gated)"}),
    ]
    if course.name == "Failing Course":
        kinds.append(("failed", {"url": "broken.pdf", "reason": "boom"}))
    for kind, details in kinds:
        details = dict(details)
        details.setdefault("url", f"{course.name}.x")
        if on_event is not None:
            on_event(kind, **details)
    return {
        "files": sum(1 for k, _ in kinds if k == "downloaded"),
        "pages": 1,
        "skipped": 1,
        "failed": 1 if course.name == "Failing Course" else 0,
    }


def run_tui(stream, verbose=False):
    config = downloader.resolve_config({
        "canvas_host": "https://canvas.example.edu",
        "output_dir": tempfile.mkdtemp(),
        "download_files": True,
        "download_pages": True,
        "download_syllabus": True,
        "skip_images": False,
        "concurrency": 2,
    })
    old = sys.stdout
    sys.stdout = stream
    try:
        with patch.object(downloader, "load_credentials_for", return_value={"canvas_host": config["canvas_host"]}), \
             patch.object(downloader, "credentials_to_cookies", return_value={}), \
             patch("canvas_downloader.client.CanvasClient") as mock_client, \
             patch.object(downloader, "download_course", side_effect=fake_download_course):
            mock_client.return_value.get_courses_full.return_value = COURSES
            rc = downloader.cmd_tui(config, verbose=verbose)
    finally:
        sys.stdout = old
    return rc


def main() -> int:
    # --- TTY dashboard --------------------------------------------------- #
    tty = TTY()
    rc = run_tui(tty, verbose=True)
    text = tty.getvalue()

    assert rc == 1, f"tui should fail when a course fails, got {rc}"
    assert "\x1b[" in text, "TTY output should use ANSI redraws"
    assert "totals:" in text, "running totals missing"
    assert "latest: Failing Course" in text, "latest course should be precomputed across all courses"
    assert "█" in text and "░" in text, "bar must show real partial progress, not n/n=100%"
    assert "1/2 courses" in text or "0/2 courses" in text, "course progress denominator missing"
    assert "[tui] complete" in text, "final summary missing"
    assert "boom" in text, "failure reason missing from the failure log"
    assert "processing" in text, "verbose/engine log lines should be routed into the dashboard"

    # The engine must not print raw lines into the live display.
    assert "[courses] no downloadable files found" not in text

    # --- non-TTY fallback ------------------------------------------------ #
    plain = io.StringIO()
    rc_plain = run_tui(plain, verbose=True)
    plain_text = plain.getvalue()
    assert "\x1b[" not in plain_text, "non-TTY output must not contain ANSI escapes"
    assert "[1/2] Good Course" in plain_text, plain_text
    assert "done:" in plain_text, plain_text
    assert "[tui] complete" in plain_text, plain_text
    assert rc_plain == 1

    print("ALL TUI TESTS PASSED")
    return 0


def test_tui_suite():
    """Run the whole scripted suite under pytest."""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
