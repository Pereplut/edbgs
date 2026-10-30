"""Bearer-token JSON API (`/api/v1`), per `05-API.md`.

The surface is a mounted FastAPI application rather than a router on the
main app, so that the published OpenAPI document (`FR-API-04`) describes
the API alone and failures are JSON here while remaining HTML on the page
surface. `edbgs.api.v1.app` explains the choice; `edbgs.main` mounts it.
"""

from __future__ import annotations

from edbgs.api.v1.app import API_PREFIX, API_VERSION, create_api

__all__ = ["API_PREFIX", "API_VERSION", "create_api"]
