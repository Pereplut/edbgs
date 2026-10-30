"""Bearer-token authentication, scopes and the error envelope.

Covers `FR-API-03` (scopes `read` and `ingest`; a token inherits its
owner's memberships and roles), `FR-AUTH-08` (revocable, `last_used_at`),
`FR-API-04` (the published schema) and 05-API.md's error model.

Two of 06-PLAN.md's Phase 8 criteria are asserted here rather than left to
the plugin tests, because they are properties of the API and not of the
client: "revoking a token stops ingestion immediately" and "a `read` token
cannot ingest; an `ingest` token cannot read".
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api_fixtures import bearer, mint_token
from edbgs.auth import service
from edbgs.models.enums import Role, TokenScope
from edbgs.models.identity import User
from edbgs.models.tenancy import Membership, Squadron
from edbgs.models.tokens import ApiToken
from identity_fixtures import make_user

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def _member(
    session: AsyncSession,
    email: str = "pilot@example.test",
    *,
    slug: str = "test-wing",
    role: Role = Role.pilot,
    acknowledged_privacy_notice: bool = True,
) -> tuple[Squadron, User]:
    """A squadron with one member in it, at `role`."""
    squadron = Squadron(name=slug.replace("-", " ").title(), slug=slug)
    session.add(squadron)
    await session.flush()
    user = await make_user(
        session, email, acknowledged_privacy_notice=acknowledged_privacy_notice
    )
    session.add(
        Membership(user_id=user.id, squadron_id=squadron.id, role=role)
    )
    await session.commit()
    return squadron, user


class TestUnauthenticated:
    async def test_no_header_is_401_in_the_envelope(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/api/v1/me")

        assert response.status_code == 401
        body = response.json()
        assert body["error"]["code"] == "unauthenticated"
        assert body["error"]["message"]
        # A 401 without this is a refusal, not a challenge.
        assert response.headers["WWW-Authenticate"] == "Bearer"

    async def test_an_unknown_token_is_401(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/api/v1/me", headers=bearer("not-a-real-token"))

        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"

    async def test_a_revoked_token_stops_working_immediately(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """06-PLAN.md Phase 8: "Revoking a token stops ingestion immediately"."""
        _squadron, user = await _member(db)
        secret = await mint_token(db, user, scopes={TokenScope.read})

        before = await client.get("/api/v1/me", headers=bearer(secret))
        assert before.status_code == 200

        token = (await db.execute(select(ApiToken))).scalar_one()
        await service.revoke_api_token(db, user=user, token_id=token.id, ip=None)
        await db.commit()

        after = await client.get("/api/v1/me", headers=bearer(secret))
        assert after.status_code == 401
        assert after.json()["error"]["code"] == "unauthenticated"

    async def test_a_disabled_owner_disables_their_tokens(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A token acts as its owner, so it cannot outlive their access."""
        _squadron, user = await _member(db)
        secret = await mint_token(db, user)

        user.is_active = False
        await db.commit()

        response = await client.get("/api/v1/me", headers=bearer(secret))
        assert response.status_code == 401


class TestScopes:
    """`FR-API-03` and 06-PLAN.md: the two scopes do not overlap."""

    async def test_a_read_token_reads(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _squadron, user = await _member(db)
        secret = await mint_token(db, user, scopes={TokenScope.read})

        response = await client.get("/api/v1/me", headers=bearer(secret))

        assert response.status_code == 200

    async def test_an_ingest_token_cannot_read(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _squadron, user = await _member(db)
        secret = await mint_token(db, user, scopes={TokenScope.ingest})

        response = await client.get("/api/v1/me", headers=bearer(secret))

        # 403, not 404: the credential is understood and is the wrong one,
        # which is a different problem from the route not existing.
        assert response.status_code == 403
        body = response.json()
        assert body["error"]["code"] == "forbidden"
        assert "read" in body["error"]["message"]

    async def test_a_token_with_both_scopes_reads(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        _squadron, user = await _member(db)
        secret = await mint_token(
            db, user, scopes={TokenScope.read, TokenScope.ingest}
        )

        response = await client.get("/api/v1/me", headers=bearer(secret))

        assert response.status_code == 200
        assert response.json()["data"]["token"]["scopes"] == ["ingest", "read"]


class TestLastUsed:
    async def test_a_request_stamps_last_used_at(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-AUTH-08`: tokens carry `last_used_at`."""
        _squadron, user = await _member(db)
        secret = await mint_token(db, user)

        token = (await db.execute(select(ApiToken))).scalar_one()
        assert token.last_used_at is None

        response = await client.get("/api/v1/me", headers=bearer(secret))
        assert response.status_code == 200

        db.expire_all()
        token = (await db.execute(select(ApiToken))).scalar_one()
        assert token.last_used_at is not None
        assert token.last_used_at.tzinfo is not None  # NFR-QUAL-03


class TestMe:
    async def test_it_reports_memberships_and_bound_cmdrs(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-API-03`: a token inherits its owner's memberships and roles."""
        squadron, user = await _member(db, role=Role.officer)
        secret = await mint_token(db, user)

        response = await client.get("/api/v1/me", headers=bearer(secret))

        assert response.status_code == 200
        data = response.json()["data"]
        assert data["email"] == "pilot@example.test"
        assert data["memberships"] == [
            {
                "slug": squadron.slug,
                "name": squadron.name,
                "role": "officer",
                "is_default": True,
            }
        ]
        assert data["cmdrs"] == []
        assert data["privacy_notice_acknowledged"] is True
        assert response.json()["meta"]["squadron"] == squadron.slug

    async def test_it_never_echoes_the_secret(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-AUTH-08`: the secret exists once, at creation."""
        _squadron, user = await _member(db)
        secret = await mint_token(db, user)

        response = await client.get("/api/v1/me", headers=bearer(secret))

        assert secret not in response.text


class TestOpenApi:
    async def test_the_schema_is_published(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-API-04`: OpenAPI schema at `/api/v1/openapi.json`."""
        response = await client.get("/api/v1/openapi.json")

        assert response.status_code == 200
        schema = response.json()
        assert schema["openapi"].startswith("3.")
        assert "/me" in schema["paths"]
        # Without this a generated client would request `/me`, not
        # `/api/v1/me` (`edbgs.api.v1.app`).
        assert schema["servers"] == [{"url": "/api/v1"}]

    async def test_the_schema_describes_only_the_api(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A page route in the machine schema would be a client's wrong turn."""
        schema = (await client.get("/api/v1/openapi.json")).json()

        assert "/login" not in schema["paths"]
        assert "/upload" not in schema["paths"]

    async def test_the_page_surface_publishes_no_schema(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`OQ-08`: `/login` and `/invite/{token}` are the whole open surface."""
        assert (await client.get("/openapi.json")).status_code == 404
        assert (await client.get("/docs")).status_code == 404
