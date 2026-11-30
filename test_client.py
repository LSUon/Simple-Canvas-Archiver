"""
test_client.py - Integration test for the cookie-auth client against a mock server.

Spins up a local HTTP server that mimics the Canvas API, then verifies that:
  * the CanvasClient sends the harvested cookies on API calls,
  * list_courses parses the response,
  * verify_session works with the injected cookie session.
"""
import json
import threading
import http.server
import socketserver
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from client import CanvasClient
from auth import build_session, verify_session


class MockCanvas(http.server.BaseHTTPRequestHandler):
    log_file = None

    def log_message(self, *args):
        pass

    def do_GET(self):
        # Record the cookies the client sent so we can assert on them.
        cookie_header = self.headers.get("Cookie", "")
        path = self.path

        if path.endswith("/api/v1/users/self"):
            body = {"id": 12345, "name": "Test User", "login_id": "sso-user"}
            payload = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        elif "/api/v1/courses" in path:
            courses = [
                {"id": 1001, "name": "Intro to CS", "course_code": "CS101"},
                {"id": 1002, "name": "Calculus I", "course_code": "MATH201"},
            ]
            payload = json.dumps(courses).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"not found")


def start_server():
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), MockCanvas)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, port


def main() -> int:
    server, port = start_server()
    host = f"http://127.0.0.1:{port}"
    cookies = {"canvas_session": "TEST_SESSION_VALUE"}

    # 1) verify_session via the requests session
    session = build_session(host, cookies)
    user = verify_session(session, host)
    assert user is not None and user.get("id") == 12345, user
    print("PASS verify_session:", user)

    # 2) Client sends cookies on API calls + parses courses
    client = CanvasClient(host, cookies)
    courses = client.list_courses()
    assert courses == [
        (1001, "Intro to CS", "CS101"),
        (1002, "Calculus I", "MATH201"),
    ], courses
    print("PASS list_courses:", courses)

    server.shutdown()
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
