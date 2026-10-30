"""Bearer-token authentication for `/api/v1`.

Implements FR-AUTH-08's read side (tokens are hashed at rest, revocable,
and carry `last_used_at`) and FR-API-03 ("tokens inherit the owner's
squadron memberships and role"), which is why nothing here reads a role
from the token: the `Principal` is assembled from the *owner's* memberships
by the same `load_principal` the session path uses. A token is a way to
authenticate as a user, never a second, parallel authorisation model.

**A token is looked up by hash, not compared.** `token_hash` is unique, so
the database finds the row in one indexed probe; there is no candidate set
to walk and therefore nothing to compare in non-constant time
(`edbgs.auth.secrets` explains why a fast digest is the right primitive for
a server-generated secret).

**A password change does not revoke a token.** `FR-AUTH-04` rotates
`session_epoch` so that cookies issued before a password change stop
working, and deliberately does not apply here: a token is a separate,
named, individually revocable credential (`FR-AUTH-08`), and silently
killing a pilot's EDMC plugin because they changed their password would
make the two look like one credential when they are not. Revocation is the
explicit action, and it takes effect immediately (`UC-02` 3a).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import queries
from edbgs.auth.principal import Principal
from edbgs.auth.secrets import hash_token
from edbgs.models.enums import TokenScope
from edbgs.models.tokens import ApiToken

logger = logging.getLogger(__name__)

BEARER_SCHEME = "Bearer"

# `last_used_at` answers "is this token still in use" (`FR-AUTH-08`), which
# is a question about days, not seconds. A plugin posting every 30 s would
# otherwise make one UPDATE per batch forever, so the column is advanced at
# most once per interval and the stamp is understood to be coarse.
LAST_USED_RESOLUTION_SECONDS = 300.0


@dataclass(frozen=True, slots=True)
class BearerIdentity:
    """An authenticated token and the principal it acts as."""

    principal: Principal
    token_id: int
    token_name: str
    scopes: frozenset[TokenScope]

    def has_scope(self, scope: TokenScope) -> bool:
        return scope in self.scopes


def extract_bearer(header_value: str | None) -> str | None:
    """The secret from an `Authorization` header, or None if there is none.

    Tolerant about the scheme's case, because HTTP auth schemes are
    case-insensitive and a client that sends `bearer` is not wrong. Strict
    about everything else: a header with no scheme, a different scheme, or
    an empty credential is treated as absent rather than guessed at.
    """
    if not header_value:
        return None
    scheme, _, credential = header_value.partition(" ")
    if scheme.lower() != BEARER_SCHEME.lower():
        return None
    secret = credential.strip()
    return secret or None


def _parse_scopes(stored: list[str]) -> frozenset[TokenScope]:
    """Known scopes from the token's `text[]`, ignoring anything unrecognised.

    `api_token.scopes` is text rather than an enum array so that adding a
    scope is a data change (see the model). The cost of that choice is that
    a value may not be a scope this version knows, and the safe reading of
    an unknown scope is that it grants nothing.
    """
    scopes: set[TokenScope] = set()
    for value in stored:
        try:
            scopes.add(TokenScope(value))
        except ValueError:
            logger.warning("auth.unknown_token_scope", extra={"scope": value})
    return frozenset(scopes)


async def authenticate_bearer(
    session: AsyncSession, secret: str
) -> BearerIdentity | None:
    """Resolve a bearer secret to its owner, or None if it grants nothing.

    None covers every "this credential does not work" case without
    distinguishing them to the caller — unknown, revoked, or owned by a
    disabled account all look the same from outside, for the same reason a
    squadron the caller is not in is `404` rather than `403` (05-API.md).
    The distinctions are logged, not returned.
    """
    row = (
        await session.execute(
            select(ApiToken).where(ApiToken.token_hash == hash_token(secret))
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    if row.revoked_at is not None:
        logger.info("auth.token_revoked_used", extra={"token_id": row.id})
        return None

    user = await queries.load_user(session, row.user_id)
    if user is None or not user.is_active:
        logger.info("auth.token_inactive_owner", extra={"token_id": row.id})
        return None

    _touch(row)
    return BearerIdentity(
        principal=await queries.load_principal(session, user),
        token_id=row.id,
        token_name=row.name,
        scopes=_parse_scopes(row.scopes),
    )


def _touch(token: ApiToken) -> None:
    """Advance `last_used_at`, at most once per `LAST_USED_RESOLUTION_SECONDS`."""
    now = datetime.now(UTC)
    last = token.last_used_at
    if last is not None and (now - last).total_seconds() < LAST_USED_RESOLUTION_SECONDS:
        return
    token.last_used_at = now


__all__ = [
    "BEARER_SCHEME",
    "BearerIdentity",
    "authenticate_bearer",
    "extract_bearer",
]
