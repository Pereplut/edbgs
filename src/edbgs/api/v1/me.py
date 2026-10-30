"""`GET /api/v1/me` — who this token acts as.

Implements the `/me` row of 05-API.md's read table and FR-API-03's visible
half: a client discovers its squadron slugs, its roles and its bound
commanders here, because a token carries none of them itself.

Needs only the `read` scope. An `ingest`-only token — the one the EDMC
plugin is configured with — therefore cannot call it, which is the correct
reading of "a `read` token cannot ingest; an `ingest` token cannot read"
(06-PLAN.md Phase 8) even though it makes `/me` unavailable to the plugin.
The plugin does not need it: it posts to one endpoint and reads the status
code.
"""

from __future__ import annotations

from fastapi import APIRouter

from edbgs.api.v1.dependencies import DbSession, ReadIdentity
from edbgs.auth import queries
from edbgs.schemas.api import Item, Meta
from edbgs.schemas.api_identity import BoundCmdrOut, MeOut

router = APIRouter(tags=["identity"])


@router.get(
    "/me",
    response_model=Item[MeOut],
    summary="Identity, memberships, roles and bound CMDRs",
)
async def read_me(identity: ReadIdentity, db: DbSession) -> Item[MeOut]:
    bindings = await queries.list_user_cmdrs(db, identity.principal.user.id)
    memberships = identity.principal.memberships
    default_slug = memberships[0].squadron.slug if memberships else None

    return Item(
        data=MeOut.build(
            identity,
            default_slug=default_slug,
            cmdrs=[
                BoundCmdrOut.from_row(binding, cmdr) for binding, cmdr in bindings
            ],
        ),
        meta=Meta(squadron=default_slug),
    )
