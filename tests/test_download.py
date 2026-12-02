"""
test_download.py - End-to-end test of the download engine.

Spins up a mock Canvas server, stores fake credentials pointing at it, runs the
`download` command, and asserts the resulting archive structure.
"""
import json
import tempfile
import threading
import http.server
import socketserver
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))

from canvas_downloader import auth as auth_mod
from canvas_downloader.downloader import main as cli_main


FILES = {
    "1001": [
        {"id": 10001, "name": "syllabus.pdf", "path": "week1", "upload_id": "u1", "url": "/files/10001/syllabus.pdf", "content": "PDFDATA-syllabus"},
        {"id": 10002, "name": "notes.zip", "path": "week1/notes", "upload_id": "u2", "url": "/files/10002/notes.zip", "content": "ZIPDATA-notes"},
    ],
    "1002": [
        {"id": 20001, "name": "problemset.pdf", "path": "ps", "upload_id": "u3", "url": "/files/20001/problemset.pdf", "content": "PDFDATA-ps"},
    ],
}

PAGES = {
    "1001": [
        {"title": "Syllabus Overview", "url": "syllabus-overview", "body": "<h1>Syllabus Overview</h1><p>Week 1 details.</p>"},
        {"title": "Grading", "url": "grading", "body": "<h2>Grading</h2><p>100 points.</p>"},
    ],
    "1002": [
        {"title": "Course Notes", "url": "course-notes", "body": "<p>Calculus notes.</p>"},
    ],
}

SYLLABUS = {
    "1001": "# Intro to CS syllabus\nWelcome!",
    "1002": "# Calculus I syllabus\nIntegrate well.",
}
NAMES = {
    "1001": "Intro to CS",
    "1002": "Calculus I",
}


def _content_for(path: str):
    for cid, files in FILES.items():
        for f in files:
            if f["url"] in path:
                return f["content"].encode()
    return None


class MockCanvas(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send_json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.endswith("/api/v1/users/self"):
            self._send_json(200, {"id": 42, "name": "Test User", "login_id": "sso-user"})
        elif path == "/api/v1/courses" or path.startswith("/api/v1/courses?"):
            # First page of the course list; pagination follow-ups get no more.
            self._send_json(200, [
                {"id": 1001, "name": "Intro to CS", "course_code": "CS101"},
                {"id": 1002, "name": "Calculus I", "course_code": "MATH201"},
            ])
        elif path.startswith("/api/v1/courses/"):
            segments = path.split("/")
            # ['', 'api', 'v1', 'courses', '<cid>', <maybe resource>]
            cid = segments[4]
            if len(segments) > 5 and segments[5] == "files":
                self._send_json(200, FILES.get(cid, []))
            elif len(segments) > 5 and segments[5] == "pages":
                self._send_json(200, PAGES.get(cid, []))
            else:
                self._send_json(200, {
                    "id": cid,
                    "name": NAMES.get(cid, f"Course {cid}"),
                    "syllabus": SYLLABUS.get(cid, "# none"),
                })
        elif "/wiki/raw/" in path:
            self.send_response(200)
            data = b"<html><body>RAW PAGE CONTENT</body></html>"
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif "/files/" in path:
            content = _content_for(path)
            if content is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
        else:
            self.send_response(404)
            self.end_headers()


def main() -> int:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MockCanvas)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = f"http://127.0.0.1:{port}"

    # Redirect credentials to a temp file so we don't touch real creds.
    tmp = Path(tempfile.mkdtemp())
    orig_path = auth_mod.CREDENTIALS_FILE
    auth_mod.CREDENTIALS_FILE = tmp / "credentials.json"
    auth_mod.persist_credentials({
        "canvas_host": host,
        "username": "sso-user",
        "canvas_session": "TEST_SESSION",
        "all_cookies": {"canvas_session": "TEST_SESSION"},
        "verified_at": "now",
    })

    config = {
        "canvas_host": host,
        "username": "sso-user",
        "output_dir": str(tmp / "archive"),
        "download_files": True,
        "download_pages": True,
        "download_syllabus": True,
        "concurrency": 4,
        "browser_headless": True,
        "login_timeout": 60,
        "connect_timeout": 10.0,
        "read_timeout": 10.0,
        "max_backoff": 30.0,
    }
    (tmp / "config.json").write_text(json.dumps(config), encoding="utf-8")

    rc = cli_main(["--config", str(tmp / "config.json"), "download"])
    assert rc == 0, f"download returned {rc}"

    archive = tmp / "archive"
    import os as _os
    print("---- ARCHIVE TREE ----")
    for root, dirs, files in _os.walk(archive):
        for f in sorted(files):
            print("  ", Path(root) / f)
    print(" --------------------")

    assert (archive / "Intro to CS" / "Syllabus.txt").read_text() == "# Intro to CS syllabus\nWelcome!"
    assert (archive / "Calculus I" / "Syllabus.txt").read_text() == "# Calculus I syllabus\nIntegrate well."
    assert (archive / "Intro to CS" / "week1" / "syllabus.pdf").read_text() == "PDFDATA-syllabus"
    assert (archive / "Intro to CS" / "week1" / "notes" / "notes.zip").read_text() == "ZIPDATA-notes"
    assert (archive / "Calculus I" / "ps" / "problemset.pdf").read_text() == "PDFDATA-ps"
    assert (archive / "Intro to CS" / "Pages" / "Syllabus Overview.html").exists()
    assert (archive / "Intro to CS" / "Pages" / "Grading.html").exists()
    assert (archive / "Calculus I" / "Pages" / "Course Notes.html").exists()

    auth_mod.CREDENTIALS_FILE = orig_path
    server.shutdown()
    print("ALL DOWNLOAD TESTS PASSED")
    return 0


def test_download_suite():
    """Run the whole scripted suite under pytest."""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
