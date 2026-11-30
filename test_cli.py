"""
test_cli.py - End-to-end test of the CLI command dispatch.

Verifies that `list`, `verify`, and `logout` behave correctly when backed by a
mock Canvas server + stored credentials.
"""
import json
import tempfile
import threading
import http.server
import socketserver
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))

import auth as auth_mod
from downloader import main as cli_main


NAMES = {"1001": "Intro to CS", "1002": "Calculus I"}
SYLLABUS = {"1001": "# Intro syllabus\nHi", "1002": "# Calculus syllabus\nBye"}


class Mock(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path.endswith("/api/v1/users/self"):
            self._json(200, {"id": 42, "name": "Test User", "login_id": "sso-user"})
        elif path == "/api/v1/courses" or path.startswith("/api/v1/courses?"):
            self._json(200, [
                {"id": 1001, "name": NAMES["1001"], "course_code": "CS101"},
                {"id": 1002, "name": NAMES["1002"], "course_code": "MATH201"},
            ])
        elif path.startswith("/api/v1/courses/"):
            seg = path.split("/")
            cid = seg[4]
            if len(seg) > 5 and seg[5] == "files":
                self._json(200, [])
            elif len(seg) > 5 and seg[5] == "pages":
                self._json(200, [])
            else:
                self._json(200, {"id": cid, "syllabus": SYLLABUS.get(cid, "# none")})
        else:
            self.send_response(404)
            self.end_headers()


def start_server():
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Mock)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def write_config(tmp, host):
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
    return tmp / "config.json"


def main() -> int:
    server, port = start_server()
    host = f"http://127.0.0.1:{port}"
    tmp = Path(tempfile.mkdtemp())

    # Store credentials pointing at the mock.
    auth_mod.CREDENTIALS_FILE = tmp / "credentials.json"
    auth_mod.persist_credentials({
        "canvas_host": host,
        "username": "sso-user",
        "canvas_session": "TEST_SESSION",
        "all_cookies": {"canvas_session": "TEST_SESSION"},
        "verified_at": "now",
    })

    config_path = write_config(tmp, host)

    # verify
    rc = cli_main(["--config", str(config_path), "verify"])
    assert rc == 0, f"verify returned {rc}"

    # list
    rc = cli_main(["--config", str(config_path), "list"])
    assert rc == 0, f"list returned {rc}"

    # logout
    rc = cli_main(["--config", str(config_path), "logout"])
    assert rc == 0, f"logout returned {rc}"

    assert not auth_mod.CREDENTIALS_FILE.exists(), "credentials should be removed after logout"

    server.shutdown()
    print("ALL CLI TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
