"""One-shot flash messages carried in a signed cookie.

Every state-changing HTML route answers with a redirect (POST/redirect/GET),
so the outcome of the action has to survive exactly one hop. A signed,
short-lived cookie does that without a server-side session store.

Signed rather than plain because the cookie's contents are rendered back
into the page: signing means the text came from this application. Jinja's
autoescaping is what stops it being markup (`NFR-SEC-03`); the signature is
what stops it being *someone else's* text.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import Request, Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from edbgs.settings import Settings
from edbgs.views.base import FlashMessage

FLASH_COOKIE = "edbgs_flash"
_SALT = "edbgs.flash.v1"
# Long enough to survive a redirect, short enough that a stale message never
# reappears on a later visit.
_MAX_AGE_SECONDS = 60


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.effective_secret_key, salt=_SALT)


def set_flash(response: Response, settings: Settings, *messages: FlashMessage) -> None:
    """Attach messages to be rendered on the next page the caller loads."""
    if not messages:
        return
    payload = json.dumps([message.model_dump() for message in messages])
    response.set_cookie(
        key=FLASH_COOKIE,
        value=_serializer(settings).dumps(payload),
        max_age=_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/",
    )


def read_flashes(request: Request, settings: Settings) -> list[FlashMessage]:
    """Read pending messages. A malformed or unsigned cookie yields nothing."""
    raw = request.cookies.get(FLASH_COOKIE)
    if not raw:
        return []

    try:
        payload: Any = _serializer(settings).loads(raw, max_age=_MAX_AGE_SECONDS)
        decoded: Any = json.loads(payload)
    except (BadSignature, ValueError):
        return []

    if not isinstance(decoded, list):
        return []

    messages: list[FlashMessage] = []
    for item in decoded:
        try:
            messages.append(FlashMessage.model_validate(item))
        except ValueError:
            continue
    return messages


def clear_flash_cookie(response: Response, settings: Settings) -> None:
    """Drop the flash cookie once its messages have been rendered."""
    response.delete_cookie(
        key=FLASH_COOKIE,
        httponly=True,
        samesite="lax",
        secure=settings.session_cookie_secure,
        path="/",
    )


def success(text: str, copyable: str | None = None) -> FlashMessage:
    return FlashMessage(level="success", text=text, copyable=copyable)


def error(text: str) -> FlashMessage:
    return FlashMessage(level="error", text=text)


def info(text: str) -> FlashMessage:
    return FlashMessage(level="info", text=text)
