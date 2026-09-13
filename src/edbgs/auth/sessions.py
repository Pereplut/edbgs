"""Signed session cookie.

Implements FR-AUTH-03 (session in a signed, `HttpOnly`, `SameSite=Lax`
cookie), FR-AUTH-04 (a password change invalidates every other session) and
the CSRF half of NFR-SEC-02 (the per-session CSRF secret lives in the
cookie payload, so there is no second store to keep in sync).

The cookie is stateless: `itsdangerous` signs `{user_id, epoch, csrf}` with
the application secret and stamps it with a timestamp that bounds its life.
FR-AUTH-04 is satisfied by `epoch`: the value is compared against
`user.session_epoch` on every request, and bumping that column invalidates
every cookie ever issued for the account. The session that performed the
change is simply re-issued at the new epoch (see `edbgs.auth.service`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from fastapi import Request, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from edbgs.auth.secrets import generate_token
from edbgs.settings import Settings

_SALT: Final = "edbgs.session.v1"


@dataclass(frozen=True, slots=True)
class SessionData:
    """The payload carried by a valid session cookie."""

    user_id: int
    epoch: int
    csrf: str


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.effective_secret_key, salt=_SALT)


def new_session(user_id: int, epoch: int) -> SessionData:
    """Build a session payload with a fresh per-session CSRF secret."""
    return SessionData(user_id=user_id, epoch=epoch, csrf=generate_token())


def serialise(session: SessionData, settings: Settings) -> str:
    return _serializer(settings).dumps(
        {"uid": session.user_id, "epoch": session.epoch, "csrf": session.csrf}
    )


def deserialise(raw: str, settings: Settings) -> SessionData | None:
    """Return the payload of a valid, unexpired cookie, or None.

    Every failure mode — tampered signature, expired stamp, wrong shape,
    payload from an older cookie format — collapses to None. A caller must
    not be able to tell them apart, and a malformed cookie must never be a
    500.
    """
    try:
        payload: Any = _serializer(settings).loads(
            raw, max_age=settings.session_max_age_seconds
        )
    except (BadSignature, SignatureExpired):
        return None

    if not isinstance(payload, dict):
        return None

    user_id = payload.get("uid")
    epoch = payload.get("epoch")
    csrf = payload.get("csrf")
    if not isinstance(user_id, int) or not isinstance(epoch, int) or not isinstance(csrf, str):
        return None

    return SessionData(user_id=user_id, epoch=epoch, csrf=csrf)


def read_session(request: Request, settings: Settings) -> SessionData | None:
    """Read and validate the session cookie from a request, if present."""
    raw = request.cookies.get(settings.session_cookie_name)
    if not raw:
        return None
    return deserialise(raw, settings)


def set_session_cookie(response: Response, session: SessionData, settings: Settings) -> None:
    """Attach the session cookie: signed, `HttpOnly`, `SameSite=Lax`, `Secure`."""
    response.set_cookie(
        key=settings.session_cookie_name,
        value=serialise(session, settings),
        max_age=settings.session_max_age_seconds,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.session_cookie_name,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/",
    )
