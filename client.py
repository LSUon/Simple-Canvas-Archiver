"""
client.py - Thin Canvas API client that authenticates via session cookies.

Why a custom client
-------------------
The upstream project authenticates with a Canvas **access token**. This
downloader authenticates with a **``canvas_session`` cookie** harvested from a
browser login, because the institution forbids token creation. The stock
``canvasapi`` ``Requester`` sends a ``Authorization: Bearer <token>`` header and
never sends cookies, so it cannot be used as-is with cookie auth.

This module subclasses ``canvasapi.requester.Requester`` to inject the harvested
cookies into the underlying ``requests`` session, giving us canvasapi's object
parsing and automatic pagination while authenticating exactly like a logged-in
browser.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from canvasapi import Canvas
from canvasapi.requester import Requester

from auth import build_session


class CookieRequester(Requester):
    """
    A ``Requester`` that authenticates with session cookies instead of a token.

    It forwards to the base ``Requester`` implementation but syncs the harvested
    Canvas cookies onto the underlying ``requests`` session before each call.
    """

    def __init__(self, base_url: str, access_token: str, cookies: Optional[Dict[str, str]] = None):
        super().__init__(base_url, access_token)
        self._cookies = dict(cookies or {})

    def _sync_cookies(self) -> None:
        """Re-apply the harvested cookies onto the request session."""
        self._session.cookies.clear()
        for name, value in self._cookies.items():
            self._session.cookies.set(name, value, domain=".instructure.com", path="/")

    # Override each low-level verb so cookies are synced before delegating to the
    # base implementation. Explicit signatures keep compatibility across
    # canvasapi versions (the base ``Requester`` defines exactly these).
    def _get_request(self, url, headers, params=None, **kwargs):
        self._sync_cookies()
        return super()._get_request(url, headers, params=params, **kwargs)

    def _post_request(self, url, headers, data=None, json=None):
        self._sync_cookies()
        return super()._post_request(url, headers, data=data, json=json)

    def _put_request(self, url, headers, data=None, **kwargs):
        self._sync_cookies()
        return super()._put_request(url, headers, data=data, **kwargs)

    def _patch_request(self, url, headers, data=None, **kwargs):
        self._sync_cookies()
        return super()._patch_request(url, headers, data=data, **kwargs)

    def _delete_request(self, url, headers, data=None, **kwargs):
        self._sync_cookies()
        return super()._delete_request(url, headers, data=data, **kwargs)


class CanvasClient:
    """
    Coordinates a canvasapi ``Canvas`` (for data objects + pagination) and a
    ``requests`` session (for streaming file downloads), both authenticated with
    the same harvested cookies.
    """

    def __init__(self, host: str, cookies: Dict[str, str],
                 connect_timeout: float = 15.0, read_timeout: float = 60.0):
        self.host = host.rstrip("/")
        self.cookies = dict(cookies)
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout

        # Authenticated data layer (canvasapi), cookie-backed.
        # canvasapi 3.6+ creates its own Requester internally, so we build the
        # Canvas normally and then swap in our cookie-authenticating requester.
        # ``self.__requester`` is name-mangled to ``_Canvas__requester``.
        canvas = Canvas(self.host, "cookie")
        canvas._Canvas__requester = CookieRequester(self.host, "cookie", cookies=cookies)
        self.canvas = canvas

        # Download layer: a requests session pre-populated with Canvas cookies.
        self.session = build_session(self.host, cookies)

    # ------------------------------------------------------------------ #
    # Course listing
    # ------------------------------------------------------------------ #

    def list_courses(self) -> List[Tuple[int, str, str]]:
        """Return ``(id, name, course_code)`` for every enrolled student course."""
        courses = self.canvas.get_courses(enrollment_type=["student"], sort_by="course_code")
        result = []
        for c in courses:
            result.append((c.id, getattr(c, "name", "") or "", getattr(c, "course_code", "") or ""))
        return result

    def get_courses_full(self) -> list:
        """
        Return full ``Course`` objects (including syllabus) for all enrolled
        courses. Full detail objects are needed so ``course.syllabus`` is populated.
        """
        summary = self.canvas.get_courses(enrollment_type=["student"])
        full = []
        for summary_course in summary:
            try:
                full.append(self.canvas.get_course(summary_course.id))
            except Exception:  # noqa: BLE001
                # Fall back to the summary object if the detail fetch fails.
                full.append(summary_course)
        return full

    def course_files(self, course) -> list:
        """All teacher-uploaded files for a course."""
        return list(course.get_files())

    def course_pages(self, course) -> list:
        """All course pages for a course."""
        try:
            return list(course.get_pages())
        except Exception:  # noqa: BLE001
            return []
