"""Small helpers shared by the HTML routers.

Every state-changing route answers with a redirect carrying a flash message
(POST/redirect/GET), so a reload never re-submits a form, and the CSRF token
a form needs exists before the visitor has a session at all.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import RedirectResponse

from edbgs.api.html import flash
from edbgs.auth.sessions import SessionData, new_session, read_session
from edbgs.settings import Settings
from edbgs.views.base import FlashMessage

# 303 rather than 302: the response to a POST must be fetched with GET.
SEE_OTHER = 303


def redirect(
    url: str, settings: Settings, *messages: FlashMessage, status_code: int = SEE_OTHER
) -> RedirectResponse:
    response = RedirectResponse(url=url, status_code=status_code)
    flash.set_flash(response, settings, *messages)
    return response


def safe_next_url(candidate: str | None, fallback: str = "/") -> str:
    """Constrain `?next=` to a path on this site.

    An open redirect on a login form is how a phishing page borrows a real
    domain; anything that is not a single-slash-prefixed local path is
    discarded rather than sanitised.
    """
    if not candidate:
        return fallback
    if not candidate.startswith("/") or candidate.startswith("//"):
        return fallback
    return candidate


def csrf_session(request: Request, settings: Settings) -> tuple[SessionData, bool]:
    """Return a session to draw a CSRF token from, and whether it is new.

    A visitor at the login or invitation page has no session yet, but the
    form still needs a CSRF token (`NFR-SEC-02`). An anonymous session
    (`user_id = 0`) carries one; it authenticates nobody, because
    `optional_principal` looks the id up and finds no user.
    """
    existing = read_session(request, settings)
    if existing is not None:
        return existing, False
    return new_session(user_id=0, epoch=0), True
