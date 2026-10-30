"""Helpers for the `/api/v1` tests.

Tokens are minted through `edbgs.auth.service.create_api_token` rather than
inserted by hand, for the same reason the identity tests drive the real
login form: the secret the tests send is one the application actually
issued, hashed the way the application hashes it. A hand-built row with a
hand-computed digest would keep passing if `hash_token` changed.
"""

from __future__ import annotations

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import service
from edbgs.models.enums import TokenScope
from edbgs.models.identity import User


async def mint_token(
    session: AsyncSession,
    user: User,
    *,
    scopes: set[TokenScope] | None = None,
    name: str = "test token",
) -> str:
    """Issue a token for `user` and return the plain secret."""
    _token, secret = await service.create_api_token(
        session,
        user=user,
        name=name,
        scopes=scopes if scopes is not None else {TokenScope.read},
        ip=None,
    )
    await session.commit()
    return secret


def bearer(secret: str) -> dict[str, str]:
    """The header a client sends. Spelled once, so a typo fails every test."""
    return {"Authorization": f"Bearer {secret}"}


async def api_get(
    client: httpx.AsyncClient, path: str, secret: str, **params: str | int | None
) -> httpx.Response:
    """`GET /api/v1<path>` with a bearer token and query parameters."""
    return await client.get(
        f"/api/v1{path}",
        headers=bearer(secret),
        params={key: value for key, value in params.items() if value is not None},
    )


__all__ = ["api_get", "bearer", "mint_token"]
