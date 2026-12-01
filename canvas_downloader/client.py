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

from .auth import build_session


class CookieRequester(Requester):
    """
    A ``Requester`` that authenticates with session cookies instead of a token.

    canvasapi adds ``Authorization: Bearer <token>`` to every request by
    default. Canvas validates that header before it looks at session cookies,
    so an arbitrary token makes every API call fail with 401. This subclass
    disables the auth header and uses a cookie-bearing ``requests.Session``.
    """

    def __init__(self, base_url: str, cookies: Optional[Dict[str, str]] = None,
                 connect_timeout: float = 15.0, read_timeout: float = 60.0):
        super().__init__(base_url, "")
        self._cookies = dict(cookies or {})
        self._timeout = (connect_timeout, read_timeout)
        # build_session scopes the cookies to this Canvas host (custom domains
        # included) instead of the old hard-coded .instructure.com domain.
        self._session = build_session(base_url, self._cookies)

    def request(self, method, endpoint=None, headers=None, use_auth=False,
                _url=None, _kwargs=None, json=False, **kwargs):
        # Never send a bearer token: this client only has a session cookie.
        return super().request(
            method,
            endpoint=endpoint,
            headers=headers,
            use_auth=False,
            _url=_url,
            _kwargs=_kwargs,
            json=json,
            **kwargs,
        )

    # The stock low-level helpers do not forward a timeout to requests, so the
    # configured API timeouts would otherwise be ignored. These signatures match
    # the base ``Requester`` for canvasapi 3.x.
    def _get_request(self, url, headers, params=None, **kwargs):
        return self._session.get(
            url, headers=headers, params=params, timeout=self._timeout
        )

    def _post_request(self, url, headers, data=None, json=None):
        if json:
            return self._session.post(
                url, headers=headers, params=data, json=json, timeout=self._timeout
            )

        files = None
        for field, value in data:
            if field == "file":
                if isinstance(value, dict) or value is None:
                    files = value
                else:
                    files = {"file": value}
                break
        data[:] = [item for item in data if item[0] != "file"]
        return self._session.post(
            url, headers=headers, data=data, files=files, timeout=self._timeout
        )

    def _put_request(self, url, headers, data=None, **kwargs):
        return self._session.put(
            url, headers=headers, data=data, timeout=self._timeout
        )

    def _patch_request(self, url, headers, data=None, **kwargs):
        return self._session.patch(
            url, headers=headers, data=data, timeout=self._timeout
        )

    def _delete_request(self, url, headers, data=None, **kwargs):
        return self._session.delete(
            url, headers=headers, data=data, timeout=self._timeout
        )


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
        # canvasapi creates its own Requester internally, so we build the Canvas
        # normally and then swap in our cookie-authenticating requester.
        # ``self.__requester`` is name-mangled to ``_Canvas__requester``.
        canvas = Canvas(self.host, "")
        canvas._Canvas__requester = CookieRequester(
            self.host,
            cookies=cookies,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        )
        self.canvas = canvas

        # Download layer: a requests session pre-populated with Canvas cookies.
        self.session = build_session(self.host, cookies)

    # ------------------------------------------------------------------ #
    # Course listing
    # ------------------------------------------------------------------ #

    def list_courses(self) -> List[Tuple[int, str, str]]:
        """Return ``(id, name, course_code)`` for every enrolled student course."""
        courses = self.canvas.get_courses(enrollment_type="student", sort_by="course_code")
        result = []
        for c in courses:
            result.append((c.id, getattr(c, "name", "") or "", getattr(c, "course_code", "") or ""))
        return result

    def get_courses_full(self) -> list:
        """
        Return full ``Course`` objects (including syllabus) for all enrolled
        courses. Full detail objects are needed so ``course.syllabus`` is populated.
        """
        summary = self.canvas.get_courses(
            enrollment_type="student", sort_by="course_code"
        )
        full = []
        for summary_course in summary:
            try:
                detail = self.canvas.get_course(summary_course.id)
                # Record that the syllabus field was actually loaded. Without
                # this marker a transient detail-fetch failure is indistinguishable
                # from a course that genuinely has no syllabus.
                setattr(detail, "_syllabus_loaded", True)
                full.append(detail)
            except Exception:  # noqa: BLE001
                # Fall back to the summary object if the detail fetch fails.
                setattr(summary_course, "_syllabus_loaded", False)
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
