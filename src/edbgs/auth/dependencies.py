"""FastAPI dependencies for the HTML surface.

Implements the request-side of FR-AUTH-03 (session cookie), FR-AUTH-04
(a cookie issued before a password change is rejected), FR-TEN-02 (squadron
context is resolved through the caller's memberships, never from the URL
alone) and NFR-PRIV-04 (an account that has not acknowledged the privacy
notice cannot upload).

05-API.md, "Squadron context": "A user with no membership in the requested
squadron gets `404`, never `403` (do not leak existence)." That is why
`squadron_context` raises `not_found` for both "no such squadron" and "not
a member" — the two are indistinguishable to the caller by construction,
not by a later reviewer remembering to make them so.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Form, Request
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import permissions, queries
from edbgs.auth.csrf import CSRF_FIELD_NAME, csrf_token_valid
from edbgs.auth.errors import ServiceError, forbidden, not_found
from edbgs.auth.principal import Principal, SquadronMembership
from edbgs.auth.sessions import SessionData, read_session
from edbgs.settings import Settings, get_settings

if TYPE_CHECKING:
    from edbgs.sources.edsm import EdsmClient


class LoginRequired(Exception):
    """Raised when an HTML route needs a session and there is none.

    Handled by an exception handler that redirects to `/login?next=…`
    (see `edbgs.main`), rather than returning a JSON 401 a browser cannot
    act on.
    """

    def __init__(self, next_url: str) -> None:
        self.next_url = next_url
        super().__init__("login required")


def settings_dep() -> Settings:
    return get_settings()


SettingsDep = Annotated[Settings, Depends(settings_dep)]


async def db_session(settings: SettingsDep) -> AsyncIterator[AsyncSession]:
    """One transaction per request: commit on success, roll back on error."""
    from edbgs.models.session import session_scope

    async with session_scope(settings.database_url) as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(db_session)]


async def optional_session(request: Request, settings: SettingsDep) -> SessionData | None:
    return read_session(request, settings)


OptionalSession = Annotated[SessionData | None, Depends(optional_session)]


async def optional_principal(
    request: Request, session: DbSession, cookie: OptionalSession
) -> Principal | None:
    """Resolve the caller, or None when there is no usable session.

    A cookie is usable only when the account still exists, is active, and
    the cookie's epoch still matches `user.session_epoch` — which is how a
    password change logs out every other session (`FR-AUTH-04`) and how
    disabling an account drops its live sessions (`UC-13`).
    """
    if cookie is None:
        return None

    user = await queries.load_user(session, cookie.user_id)
    if user is None or not user.is_active or user.session_epoch != cookie.epoch:
        return None

    return await queries.load_principal(session, user)


OptionalPrincipal = Annotated[Principal | None, Depends(optional_principal)]


async def current_principal(request: Request, principal: OptionalPrincipal) -> Principal:
    if principal is None:
        raise LoginRequired(next_url=request.url.path)
    return principal


CurrentPrincipal = Annotated[Principal, Depends(current_principal)]


async def current_admin(principal: CurrentPrincipal) -> Principal:
    if not principal.is_global_admin:
        # An admin-only page is not something a pilot should learn exists.
        raise not_found()
    return principal


CurrentAdmin = Annotated[Principal, Depends(current_admin)]


async def privacy_acknowledged(principal: CurrentPrincipal) -> Principal:
    """Gate for anything that stores personal data (`NFR-PRIV-04`).

    Phase 1 has nothing to upload yet; the upload routes in Phase 2 depend
    on this so the rule exists before the surface it protects does.
    """
    if not principal.has_acknowledged_privacy_notice:
        raise forbidden(
            "You must acknowledge the privacy notice before uploading data. "
            "Open your profile to review it."
        )
    return principal


PrivacyAcknowledged = Annotated[Principal, Depends(privacy_acknowledged)]


def squadron_context(slug: str, principal: Principal) -> SquadronMembership:
    """The caller's entry for `slug`, or a 404 (`FR-TEN-02`, 05-API.md)."""
    entry = principal.for_slug(slug)
    if entry is None or entry.rank < permissions.PILOT:
        raise not_found("No such squadron.")
    return entry


def resolve_squadron(principal: Principal, slug: str | None) -> SquadronMembership:
    """The squadron a page is about (05-API.md "Squadron context").

    With a slug, that squadron and a 404 if the caller is not in it. Without
    one, the caller's first squadron, which is 05-API.md's "the user's
    default squadron".
    """
    if slug:
        return squadron_context(slug, principal)
    if not principal.memberships:
        raise not_found("You are not a member of any squadron.")
    return principal.memberships[0]


async def require_csrf(
    request: Request,
    cookie: OptionalSession,
    csrf_token: Annotated[str | None, Form(alias=CSRF_FIELD_NAME)] = None,
) -> None:
    """Reject a state-changing post without a matching CSRF token (`NFR-SEC-02`)."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    if not csrf_token_valid(cookie, csrf_token):
        raise ServiceError(
            "forbidden",
            "This form expired or was submitted from another site. Reload and try again.",
            None,
            403,
        )


CsrfProtected = Annotated[None, Depends(require_csrf)]


def client_ip(request: Request) -> str | None:
    """Client address for the audit log (`FR-AUTH-09`).

    Behind Caddy the socket peer is the proxy, so `X-Forwarded-For`'s first
    entry is used when present. That header is caller-controlled on a
    directly-exposed app; here nothing reaches `web` except through the
    proxy (`NFR-OPS-05`), which rewrites it.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else None


def edsm_client() -> EdsmClient:
    """The EDSM client for this request.

    A dependency rather than a constructor call inside the route, so tests
    can substitute a canned transport. A route that builds its own client is
    a route whose tests reach the real internet — which is slow, flaky, rude
    to a volunteer-run service, and silently passes when it should not.
    """
    from edbgs.sources.edsm import EdsmClient

    return EdsmClient()


EdsmDep = Annotated["EdsmClient", Depends(edsm_client)]
