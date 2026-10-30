"""The `/api/v1` sub-application.

Implements FR-API-04 (`/api/v1/openapi.json`) and gives FR-API-01/02/03 a
home that is structurally separate from the HTML surface.

**Why a mounted application rather than a prefixed router.** Three things
come out right for free, each of which would otherwise be a rule somebody
has to remember:

1. *The OpenAPI document contains the API and nothing else.* FastAPI
   generates a schema per application, so mounting means the published
   document describes `/api/v1` without the forty HTML routes that return
   pages — a client reading it sees only what it can consume
   (`FR-API-04`).
2. *Failures are JSON here and HTML there.* Exception handlers are
   per-application and are not inherited, so the same `ServiceError`
   becomes an envelope on this app and a rendered page on the main one,
   decided by which application handled the request rather than by a
   handler that inspects the path and hopes the prefix never changes.
3. *The surfaces cannot be confused for one another.* There is no session
   dependency reachable from this application and no CSRF form field in
   it; authentication is a bearer token or nothing
   (`edbgs.api.v1.dependencies`).

`servers` is set explicitly because a mounted application's paths are
relative to its mount: without it, the schema would advertise `/systems`
for a route served at `/api/v1/systems` and every generated client would be
wrong by a prefix.
"""

from __future__ import annotations

from fastapi import FastAPI

from edbgs import PROJECT_NAME
from edbgs.api.v1 import factions, ingest, market, me, systems, ticks
from edbgs.api.v1.errors import install_handlers
from edbgs.schemas.api import ErrorResponse

API_PREFIX = "/api/v1"
API_VERSION = "1"

DESCRIPTION = f"""\
Machine interface to {PROJECT_NAME}: read access to monitored systems,
factions, presences, activity, ticks and markets, and ingest access for the
EDMC plugin.

**Authentication.** `Authorization: Bearer <token>`. Tokens are created on
the profile page, are shown once, and carry the scopes `read` and/or
`ingest`. A token acts as its owner and inherits their squadron memberships
and roles; it carries no permissions of its own.

**Squadron context.** Endpoints that read squadron-scoped data take
`?squadron=<slug>` and fall back to the owner's default. A slug the token's
owner is not a member of returns `404`, never `403`.

**Shape.** Every response is an envelope: `data`, optional `next_cursor`,
and `meta`. Every object carrying observed data also carries `observed_at`,
`source` and `age_seconds`, so a client can apply its own staleness rule.

**Failures.** One shape, `{{"error": {{"code", "message", "details"}}}}`,
with `code` drawn from a published list.
"""

# Attached to every route so the published document describes the failure
# shape rather than leaving a client to discover it by causing one.
ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse, "description": "validation_failed"},
    401: {"model": ErrorResponse, "description": "unauthenticated"},
    403: {"model": ErrorResponse, "description": "forbidden"},
    404: {"model": ErrorResponse, "description": "not_found"},
}


def create_api() -> FastAPI:
    """Build the JSON API application mounted at `/api/v1`."""
    api = FastAPI(
        title=f"{PROJECT_NAME} API",
        version=API_VERSION,
        description=DESCRIPTION,
        # Served at `/api/v1/openapi.json` once mounted (`FR-API-04`).
        openapi_url="/openapi.json",
        # No Swagger UI and no ReDoc. Both load their JavaScript and CSS
        # from a CDN, and `NFR-SEC-02`'s CSP allows scripts and styles from
        # this origin only (`edbgs.main.CONTENT_SECURITY_POLICY`) — so the
        # pages would render blank, which is worse than not serving them.
        # `FR-API-04` asks for the schema, and the schema is published;
        # anyone wanting a rendered view can point their own viewer at it.
        docs_url=None,
        redoc_url=None,
        servers=[{"url": API_PREFIX}],
        responses=ERROR_RESPONSES,
    )

    install_handlers(api)
    api.include_router(me.router)
    api.include_router(systems.router)
    api.include_router(factions.router)
    api.include_router(market.router)
    api.include_router(ticks.router)
    api.include_router(ingest.router)

    return api


__all__ = ["API_PREFIX", "API_VERSION", "create_api"]
