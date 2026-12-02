"""
test_engine.py - Focused tests for module/file discovery in courses.py.

Uses a fake requests session so no network is involved. Covers:
  * files embedded in module page bodies (folder from the enclosing heading),
  * files attached directly to a module (type=File),
  * external URLs counted as skips, not downloads,
  * skip_images filtering,
  * _classify_file using stream=True (never buffering a whole file body).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from canvas_downloader.courses import (
    _download_files_via_modules,
    _stream_file,
    _unique_destinations,
    safe_name,
)


class Resp:
    def __init__(self, status=200, json_data=None, text="",
                 url="https://canvas.test/", content_type="application/json"):
        self.status_code = status
        self._json = json_data
        self.text = text
        self.url = url
        self.headers = {"Content-Type": content_type}
        self.closed = False

    def json(self):
        if self._json is None:
            raise ValueError("not json")
        return self._json

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.responses = []

    def get(self, url, timeout=None, stream=False):
        self.calls.append({"url": url, "stream": stream})
        for needle, factory in self.routes:
            if needle in url:
                resp = factory() if callable(factory) else factory
                self.responses.append((url, resp))
                return resp
        return Resp(status=404)


PAGE_BODY = (
    "<h2>Week 1</h2>"
    '<a href="https://canvas.test/courses/1/files/111" title="notes.pdf">notes</a>'
)

MODULES = [{"id": 10, "name": "Week 2"}]
ITEMS = [
    {"type": "Page", "url": "https://canvas.test/api/v1/courses/1/pages/lecture"},
    {"type": "File", "content_id": 222, "title": "slides.pdf",
     "url": "https://canvas.test/api/v1/courses/1/files/222"},
    {"type": "File", "content_id": 333, "title": "diagram.png",
     "url": "https://canvas.test/api/v1/courses/1/files/333"},
    {"type": "ExternalUrl", "title": "Reading",
     "external_url": "https://example.com/reading"},
    {"type": "SubHeader", "title": "ignored"},
]


def make_session():
    return FakeSession([
        ("modules/10/items", lambda: Resp(json_data=ITEMS)),
        ("/modules", lambda: Resp(json_data=MODULES)),
        ("/pages/lecture", lambda: Resp(json_data={"body": PAGE_BODY})),
        ("files/111", lambda: Resp(json_data={"display_name": "notes.pdf"})),
        ("files/222", lambda: Resp(json_data={"display_name": "slides.pdf"})),
        ("files/333", lambda: Resp(content_type="image/png")),
    ])


def _check_discovery(skip_images: bool):
    session = make_session()
    course_dir = Path("/archive/Course")
    results, skipped = _download_files_via_modules(
        session, "https://canvas.test", 1, course_dir, skip_images=skip_images
    )
    dests = {str(dest) for _, dest in results}
    assert "/archive/Course/Week 1/notes.pdf" in dests, dests
    assert "/archive/Course/Week 2/slides.pdf" in dests, dests
    assert any(u == "https://example.com/reading" for u, _ in skipped), skipped

    if skip_images:
        assert not any("diagram" in d for d in dests), dests
        assert any("files/333" in u and "image" in r for u, r in skipped), skipped
    else:
        assert "/archive/Course/Week 2/diagram.png" in dests, dests

    # Classification must stream (headers only), and close the response.
    for call in session.calls:
        if "/files/" in call["url"]:
            assert call["stream"], f"file classification buffered {call['url']}"
    for url, resp in session.responses:
        if "/files/" in url:
            assert resp.closed, f"response for {url} was not closed"


def test_safe_name():
    flattened = safe_name("../../etc/passwd")
    assert "/" not in flattened and "\\" not in flattened, flattened
    assert flattened not in (".", ".."), flattened
    assert safe_name("..") == "unnamed"
    assert safe_name("  ") == "unnamed"
    assert safe_name("a\x00b") == "a_b"

    long_name = "x" * 400 + ".pdf"
    capped = safe_name(long_name)
    assert len(capped.encode("utf-8")) <= 200, len(capped.encode("utf-8"))
    assert capped.endswith(".pdf"), capped
    # Different long names must not collapse onto the same path.
    other = safe_name("x" * 399 + "y.pdf")
    assert capped != other


def test_unique_destinations():
    items = [
        ("u1", Path("/a/x.pdf")),
        ("u2", Path("/a/x.pdf")),
        ("u3", Path("/a/x (2).pdf")),
        ("u4", Path("/a/y.pdf")),
    ]
    unique = _unique_destinations(items)
    dests = [str(dest) for _, dest in unique]
    assert len(set(dests)) == len(dests), dests
    assert "/a/x.pdf" in dests and "/a/y.pdf" in dests
    assert all(url in ("u1", "u2", "u3", "u4") for url, _ in unique)


class CtxResp:
    """Minimal streamed response that always fails with one HTTP status."""

    def __init__(self, status):
        self.status_code = status
        self.headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        import requests
        raise requests.HTTPError(f"{self.status_code} error", response=self)


class FailingSession:
    def __init__(self, status):
        self.status = status
        self.headers = {}
        self.calls = 0

    def get(self, url, stream=False, timeout=None):
        self.calls += 1
        return CtxResp(self.status)


def test_http_4xx_not_retried(tmp_path):
    # A 401 means the stored session expired: skip once, don't retry five times.
    session = FailingSession(401)
    dest = tmp_path / "course" / "file.pdf"
    ok = _stream_file(session, "https://canvas.test/f", dest,
                      get_config=lambda: {}, log=lambda *_: None)
    assert ok is False
    assert session.calls == 1, f"4xx should not be retried (got {session.calls})"
    assert dest.with_suffix(dest.suffix + ".skip").exists()


def main() -> int:
    import tempfile

    _check_discovery(skip_images=False)
    _check_discovery(skip_images=True)
    test_safe_name()
    test_unique_destinations()
    test_http_4xx_not_retried(Path(tempfile.mkdtemp()))
    print("ALL ENGINE TESTS PASSED")
    return 0


def test_engine_suite():
    """Run the whole scripted suite under pytest."""
    assert main() == 0


if __name__ == "__main__":
    raise SystemExit(main())
