"""FastAPI dependencies for the bearer-token JSON API.

Implements the request side of FR-API-03 (scopes `read` and `ingest`; a
token inherits its owner's memberships and roles) and 05-API.md "Auth" for
the machine surface.

The scope gate is two dependencies rather than one with an argument, so
that a route *declares* which half of the API it belongs to and the
OpenAPI document says so too. 06-PLAN.md's Phase 8 criteria — "a `read`
token cannot ingest; an `ingest` token cannot read" — are therefore
properties of the route table, not of a check each handler remembers to
make.

Squadron context is resolved exactly as on the HTML side, through
`resolve_squadron`, which 404s for "no such squadron" and "not a member"
alike (05-API.md: "do not leak existence"). Nothing here re-implements
tenancy; the point of sharing the dependency is that there is one place
where membership becomes a filter.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth.bearer import BearerIdentity, authenticate_bearer, extract_bearer
from edbgs.auth.dependencies import DbSession, SettingsDep, resolve_squadron
from edbgs.auth.errors import forbidden, not_found, unauthenticated
from edbgs.auth.principal import SquadronMembership
from edbgs.bgs import presence as bgs
from edbgs.models.enums import TokenScope
from edbgs.models.galaxy import MonitoredSystem

__all__ = [
    "ApiIdentity",
    "DbSession",
    "IngestIdentity",
    "ReadIdentity",
    "ScopedSquadron",
    "SettingsDep",
    "require_visible_system",
    "squadron_param",
    "visible_systems",
]


async def api_identity(request: Request, session: DbSession) -> BearerIdentity:
    """Authenticate the caller by bearer token, or refuse with `401`.

    No cookie fallback. The JSON API is reached by machines holding tokens,
    and accepting a session cookie here would make every `/api/v1` route a
    cross-site request forgery target the moment a browser was logged in —
    the HTML surface has CSRF tokens on its forms (`NFR-SEC-02`) precisely
    because cookies travel without the holder's intent, and a JSON endpoint
    has no form to put a token on.
    """
    secret = extract_bearer(request.headers.get("Authorization"))
    if secret is None:
        raise unauthenticated(
            "Send an API token as `Authorization: Bearer <token>`. "
            "Create one on your profile page."
        )

    identity = await authenticate_bearer(session, secret)
    if identity is None:
        # Unknown, revoked, or owned by a disabled account — one answer for
        # all three (`edbgs.auth.bearer`). Revocation taking effect here is
        # what `UC-02` 3a relies on.
        raise unauthenticated("This API token is not valid. It may have been revoked.")
    return identity


ApiIdentity = Annotated[BearerIdentity, Depends(api_identity)]


def _require(identity: BearerIdentity, scope: TokenScope) -> BearerIdentity:
    if not identity.has_scope(scope):
        held = ", ".join(sorted(value.value for value in identity.scopes)) or "none"
        raise forbidden(
            f"This token does not carry the `{scope.value}` scope (it holds: "
            f"{held}). Create a token with that scope on your profile page."
        )
    return identity


async def read_identity(identity: ApiIdentity) -> BearerIdentity:
    """Gate for every read route (`FR-API-03`)."""
    return _require(identity, TokenScope.read)


ReadIdentity = Annotated[BearerIdentity, Depends(read_identity)]


async def ingest_identity(identity: ApiIdentity) -> BearerIdentity:
    """Gate for every ingest route (`FR-API-03`).

    Also where `NFR-PRIV-04` applies to machines: an account that has not
    acknowledged the privacy notice cannot submit data through the plugin
    any more than through the upload form. The refusal names the page that
    fixes it, because a plugin can show the message but cannot click it.
    """
    _require(identity, TokenScope.ingest)
    if not identity.principal.has_acknowledged_privacy_notice:
        raise forbidden(
            "This account has not acknowledged the privacy notice, so it "
            "cannot submit data. Sign in to the site and open your profile "
            "to review it."
        )
    return identity


IngestIdentity = Annotated[BearerIdentity, Depends(ingest_identity)]


async def squadron_param(
    identity: ReadIdentity,
    squadron: Annotated[
        str | None,
        Query(description="Squadron slug. Defaults to the token owner's default."),
    ] = None,
) -> SquadronMembership:
    """The squadron this request reads, resolved through the caller's memberships.

    `?squadron=<slug>`, falling back to the owner's default (05-API.md
    "Squadron context"). A slug the caller has no membership in is `404`.
    """
    return resolve_squadron(identity.principal, squadron)


ScopedSquadron = Annotated[SquadronMembership, Depends(squadron_param)]


async def visible_systems(
    session: AsyncSession, identity: BearerIdentity, entry: SquadronMembership
) -> set[int]:
    """The system addresses this request may read (`FR-TEN-02`).

    A global admin sees every monitored system, which is how `UC-13` works
    on the page surface and must work here too, or an admin's token would
    be less capable than their cookie.
    """
    return await bgs.monitored_system_addresses(
        session, None if identity.principal.is_global_admin else entry.squadron.id
    )


async def require_visible_system(
    session: AsyncSession,
    identity: BearerIdentity,
    entry: SquadronMembership,
    system_address: int,
) -> set[int]:
    """Refuse a system outside the caller's tenancy, and return the visible set.

    `404`, never `403`: a 403 would confirm that the system is monitored by
    *somebody*, which is exactly the existence 05-API.md refuses to leak.

    A system the squadron has removed from monitoring stays readable by
    direct address, matching the page surface and the answer to `OQ-03` —
    removal hides a system from the list and keeps its history reachable.
    """
    visible = await visible_systems(session, identity, entry)
    if system_address in visible or identity.principal.is_global_admin:
        return visible

    removed = await session.get(MonitoredSystem, (entry.squadron.id, system_address))
    if removed is None:
        raise not_found("No such monitored system.")
    return visible
