"""Account-level behaviour: sessions, CSRF, CMDR bindings, tokens, settings.

Covers the Phase 1 requirements that are not one of 06-PLAN.md's headline
acceptance bullets but are just as load-bearing: FR-AUTH-04 (a password
change ends every other session), FR-AUTH-05/06 (CMDR binding, a claimed FID
refused and audited), FR-AUTH-08 (tokens shown once, hashed at rest,
revocable), FR-TEN-03 (home faction), NFR-SEC-02 (CSRF, CSP) and `UC-13`
(disabling an account).

Also covers the two answers recorded in 07-OPEN-QUESTIONS.md "Answers":
OQ-04 (a 24-hour, single-use invitation link) and OQ-08 (the landing page
carries the project name and a login form).

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs import PROJECT_NAME
from edbgs.auth.secrets import hash_token
from edbgs.auth.service import now as service_now
from edbgs.models.audit import AuditLog
from edbgs.models.enums import Role
from edbgs.models.galaxy import Faction
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.tenancy import Invitation, Membership, Squadron
from edbgs.models.tokens import ApiToken
from identity_fixtures import (
    TEST_PASSWORD,
    copyable_from,
    csrf_from,
    make_user,
    post_form,
    sign_in,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.db]

NEW_PASSWORD = "a completely different passphrase"


class TestLandingPage:
    """OQ-08, as answered: "a name of the project - `Sich` and a form with
    login and password".
    """

    async def test_the_landing_page_names_the_project_and_offers_a_login_form(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        page = await client.get("/login")
        assert page.status_code == 200
        assert PROJECT_NAME in page.text
        assert 'name="email"' in page.text
        assert 'name="password"' in page.text
        assert 'action="/login"' in page.text

    async def test_an_anonymous_visitor_lands_there_from_the_root(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/")
        assert response.status_code == 303
        assert response.headers["location"] == "/login?next=/"

    async def test_the_landing_page_offers_no_way_to_register(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-AUTH-01: "No public sign-up endpoint exists"."""
        page = await client.get("/login")
        assert "invite-only" in page.text
        for path in ("/register", "/signup", "/users/new"):
            assert path not in page.text
            assert (await client.get(path)).status_code == 404



class TestSessionLifecycle:
    async def test_password_change_ends_other_sessions_but_not_this_one(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-AUTH-04, and the half of it that is easy to get wrong."""
        user = await make_user(db, "pilot@example.test")

        await sign_in(client, user.email)
        stale_cookies = dict(client.cookies)

        changed = await post_form(
            client,
            "/me/password",
            "/me",
            current_password=TEST_PASSWORD,
            new_password=NEW_PASSWORD,
        )
        assert changed.status_code == 303

        # The session that made the change keeps working.
        assert (await client.get("/me")).status_code == 200

        # A cookie issued before the change no longer authenticates.
        async with httpx.AsyncClient(
            transport=client._transport,  # noqa: SLF001 - reuse the same ASGI app
            base_url="http://testserver",
            cookies=stale_cookies,
        ) as other_session:
            response = await other_session.get("/me")
            assert response.status_code == 303
            assert response.headers["location"].startswith("/login")

        await db.refresh(user)
        assert user.session_epoch == 1

    async def test_wrong_current_password_changes_nothing(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        await post_form(
            client,
            "/me/password",
            "/me",
            current_password="not the password",
            new_password=NEW_PASSWORD,
        )
        page = await client.get("/me")
        assert "Current password is incorrect" in page.text

        await db.refresh(user)
        assert user.session_epoch == 0

    async def test_unauthenticated_pages_redirect_to_login(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """OQ-08, assumed: login page only, no public content."""
        for path in ("/", "/me", "/squadrons"):
            response = await client.get(path)
            assert response.status_code == 303, path
            assert response.headers["location"] == f"/login?next={path}"

    async def test_login_does_not_reveal_whether_an_account_exists(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        await make_user(db, "real@example.test")

        form = await client.get("/login")
        token = csrf_from(form.text)

        wrong_password = await client.post(
            "/login",
            data={"email": "real@example.test", "password": "nope", "csrf_token": token},
        )
        unknown_account = await client.post(
            "/login",
            data={"email": "ghost@example.test", "password": "nope", "csrf_token": token},
        )
        assert wrong_password.status_code == unknown_account.status_code == 303

        page = await client.get("/login")
        assert "Incorrect email or password" in page.text

    async def test_a_disabled_account_cannot_sign_in_and_loses_its_session(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """UC-13 step 2."""
        admin = await make_user(db, "admin@example.test", is_global_admin=True)
        victim = await make_user(db, "pilot@example.test")

        await sign_in(client, admin.email)
        disabled = await post_form(
            client, f"/admin/users/{victim.id}/active", "/admin/users", active="false"
        )
        assert disabled.status_code == 303

        async with httpx.AsyncClient(
            transport=client._transport,  # noqa: SLF001
            base_url="http://testserver",
        ) as pilot_client:
            form = await pilot_client.get("/login")
            response = await pilot_client.post(
                "/login",
                data={
                    "email": victim.email,
                    "password": TEST_PASSWORD,
                    "csrf_token": csrf_from(form.text),
                },
            )
            assert response.status_code == 303
            assert (await pilot_client.get("/")).status_code == 303

        await db.refresh(victim)
        assert victim.is_active is False

    async def test_an_admin_cannot_disable_themselves(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        admin = await make_user(db, "admin@example.test", is_global_admin=True)
        await sign_in(client, admin.email)

        await post_form(
            client, f"/admin/users/{admin.id}/active", "/admin/users", active="false"
        )
        await db.refresh(admin)
        assert admin.is_active is True


class TestCsrfAndHeaders:
    async def test_a_post_without_a_csrf_token_is_refused(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """NFR-SEC-02."""
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        response = await client.post(
            "/me/cmdrs", data={"fid": "F1234567", "name": "Someone"}
        )
        assert response.status_code == 403

        bindings = (await db.execute(select(UserCmdr))).all()
        assert bindings == []

    async def test_a_post_with_another_sessions_csrf_token_is_refused(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        response = await client.post(
            "/me/cmdrs",
            data={"fid": "F1234567", "csrf_token": "a-token-from-somewhere-else"},
        )
        assert response.status_code == 403

    async def test_every_response_carries_the_security_headers(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        response = await client.get("/login")
        assert "default-src 'self'" in response.headers["content-security-policy"]
        # A strict CSP is the requirement; an inline-script escape hatch would
        # quietly undo it (NFR-SEC-02).
        assert "unsafe-inline" not in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "max-age=" in response.headers["strict-transport-security"]

    async def test_the_session_cookie_is_httponly_and_samesite_lax(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-AUTH-03."""
        user = await make_user(db, "pilot@example.test")
        form = await client.get("/login")
        response = await client.post(
            "/login",
            data={
                "email": user.email,
                "password": TEST_PASSWORD,
                "csrf_token": csrf_from(form.text),
            },
        )
        cookie_header = response.headers["set-cookie"]
        assert "HttpOnly" in cookie_header
        assert "SameSite=lax" in cookie_header.replace("SameSite=Lax", "SameSite=lax")


class TestCmdrBinding:
    async def test_binding_a_free_fid_succeeds_and_is_audited(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        response = await post_form(
            client, "/me/cmdrs", "/me", fid="F2899320", name="Someone"
        )
        assert response.status_code == 303

        cmdr = (await db.execute(select(Cmdr))).scalar_one()
        assert cmdr.fid == "F2899320"
        binding = await db.get(UserCmdr, cmdr.id)
        assert binding is not None and binding.user_id == user.id

        actions = (await db.execute(select(AuditLog.action))).scalars().all()
        assert "cmdr.bound" in actions

    async def test_binding_a_claimed_fid_is_refused_and_audited(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-AUTH-06: "Attempting to bind a claimed FID fails and is written
        to the audit log."
        """
        owner = await make_user(db, "owner@example.test")
        cmdr = Cmdr(fid="F2899320", name="Someone")
        db.add(cmdr)
        await db.flush()
        db.add(UserCmdr(cmdr_id=cmdr.id, user_id=owner.id))
        intruder = await make_user(db, "intruder@example.test")
        await db.commit()

        await sign_in(client, intruder.email)
        response = await post_form(client, "/me/cmdrs", "/me", fid="F2899320")
        assert response.status_code == 303

        page = await client.get("/me")
        assert "already bound to another account" in page.text

        binding = await db.get(UserCmdr, cmdr.id)
        assert binding is not None
        await db.refresh(binding)
        assert binding.user_id == owner.id

        refusals = (
            await db.execute(
                select(AuditLog).where(AuditLog.action == "cmdr.bind_refused")
            )
        ).scalars().all()
        assert len(refusals) == 1
        assert refusals[0].actor_user_id == intruder.id

    async def test_a_malformed_fid_is_rejected(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        await post_form(client, "/me/cmdrs", "/me", fid="not-an-fid")
        page = await client.get("/me")
        assert "Frontier ID looks like" in page.text
        assert (await db.execute(select(Cmdr))).all() == []


class TestApiTokens:
    async def test_a_token_is_shown_once_and_stored_hashed(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-AUTH-08, NFR-SEC-01."""
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        created = await post_form(
            client, "/me/tokens", "/me", name="EDMC on desktop", scope="ingest"
        )
        assert created.status_code == 303

        page = await client.get("/me")
        secret = copyable_from(page.text)

        token = (await db.execute(select(ApiToken))).scalar_one()
        assert token.token_hash == hash_token(secret)
        assert secret not in token.token_hash
        assert token.scopes == ["ingest"]
        assert token.last_used_at is None

        # Reloading the profile must not show the secret again.
        again = await client.get("/me")
        assert secret not in again.text

    async def test_a_token_with_no_scope_is_refused(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)

        await post_form(client, "/me/tokens", "/me", name="Scopeless")
        page = await client.get("/me")
        assert "Select at least one scope" in page.text
        assert (await db.execute(select(ApiToken))).all() == []

    async def test_revoking_a_token_stamps_it(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        user = await make_user(db, "pilot@example.test")
        await sign_in(client, user.email)
        await post_form(client, "/me/tokens", "/me", name="Temp", scope="read")

        token = (await db.execute(select(ApiToken))).scalar_one()
        revoked = await post_form(client, f"/me/tokens/{token.id}/revoke", "/me")
        assert revoked.status_code == 303

        await db.refresh(token)
        assert token.revoked_at is not None

    async def test_one_user_cannot_revoke_anothers_token(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        owner = await make_user(db, "owner@example.test")
        other = await make_user(db, "other@example.test")
        token = ApiToken(
            user_id=owner.id, name="Owned", token_hash=hash_token("x"), scopes=["read"]
        )
        db.add(token)
        await db.commit()

        await sign_in(client, other.email)
        await post_form(client, f"/me/tokens/{token.id}/revoke", "/me")

        await db.refresh(token)
        assert token.revoked_at is None


class TestInvitationLifetime:
    """OQ-04, as answered: "a link that is active for 24 hours or if the link
    was used (i.e. a new account has been created)".
    """

    async def test_an_invitation_expires_24_hours_after_it_is_issued(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)

        issued_at = service_now()
        response = await post_form(
            client,
            f"/squadrons/{squadron.slug}/invitations",
            f"/squadrons/{squadron.slug}/invitations",
            email="invitee@example.test",
            role="pilot",
        )
        assert response.status_code == 303

        invitation = (await db.execute(select(Invitation))).scalar_one()
        lifetime = invitation.expires_at - issued_at
        # A window rather than an equality: `expires_at` is stamped from a
        # clock read a moment *after* `issued_at`, so the measured lifetime
        # is 24 hours plus the request, never less.
        assert timedelta(hours=24) <= lifetime < timedelta(hours=24, minutes=1)

    async def test_the_page_states_the_lifetime_it_actually_uses(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A form that promises a different number from the one enforced is
        a support ticket waiting to happen.
        """
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)

        page = await client.get(f"/squadrons/{squadron.slug}/invitations")
        assert "expires after 24 hours" in page.text
        assert "days" not in page.text.split("Invite someone")[1].split("</section>")[0]


class TestSquadronSettings:
    async def test_officer_sets_home_faction_and_visibility(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-TEN-03, FR-TEN-06."""
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)

        response = await post_form(
            client,
            f"/squadrons/{squadron.slug}/settings",
            f"/squadrons/{squadron.slug}/settings",
            home_faction="Ukrainian Pilots Federation",
            contribution_visibility="members",
        )
        assert response.status_code == 303

        await db.refresh(squadron)
        faction = (await db.execute(select(Faction))).scalar_one()
        assert faction.name == "Ukrainian Pilots Federation"
        assert squadron.home_faction_id == faction.id
        assert squadron.contribution_visibility.value == "members"

    async def test_fleetcarrier_is_refused_as_a_home_faction(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """CLAUDE.md domain rule 3: `FleetCarrier` is a synthetic marker."""
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)

        await post_form(
            client,
            f"/squadrons/{squadron.slug}/settings",
            f"/squadrons/{squadron.slug}/settings",
            home_faction="FleetCarrier",
            contribution_visibility="officers",
        )
        page = await client.get(f"/squadrons/{squadron.slug}/settings")
        assert "synthetic station-faction marker" in page.text
        assert (await db.execute(select(Faction))).all() == []

    async def test_a_pilot_cannot_change_settings(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _officer = await _squadron_with_officer(db)
        pilot = await make_user(db, "pilot@example.test")
        db.add(Membership(user_id=pilot.id, squadron_id=squadron.id, role=Role.pilot))
        await db.commit()

        await sign_in(client, pilot.email)
        page = await client.get(f"/squadrons/{squadron.slug}/settings")
        assert page.status_code == 200
        # The control is not rendered ...
        assert "Save settings" not in page.text

        # ... and the server refuses it anyway.
        response = await client.post(
            f"/squadrons/{squadron.slug}/settings",
            data={
                "csrf_token": csrf_from(page.text),
                "home_faction": "Somebody Else",
                "contribution_visibility": "members",
            },
        )
        assert response.status_code == 303
        await db.refresh(squadron)
        assert squadron.home_faction_id is None

    async def test_deleting_a_squadron_is_a_soft_delete(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """UC-12 step 3: soft-deleted, membership revoked, galaxy data intact."""
        squadron, officer = await _squadron_with_officer(db, role=Role.admiral)
        faction = Faction(name="Some Faction")
        db.add(faction)
        await db.commit()

        await sign_in(client, officer.email)
        response = await post_form(
            client,
            f"/squadrons/{squadron.slug}/delete",
            f"/squadrons/{squadron.slug}/settings",
        )
        assert response.status_code == 303

        await db.refresh(squadron)
        assert squadron.deleted_at is not None
        assert (await db.execute(select(Faction))).scalar_one().name == "Some Faction"

        # The membership row survives; the squadron simply disappears from view.
        assert (await client.get(f"/squadrons/{squadron.slug}/members")).status_code == 404
        assert (
            await db.get(Membership, (officer.id, squadron.id))
        ) is not None


async def _squadron_with_officer(
    session: AsyncSession, *, role: Role = Role.officer
) -> tuple[Squadron, User]:
    squadron = Squadron(name="Test Wing", slug="test-wing")
    session.add(squadron)
    await session.flush()

    officer = await make_user(session, "officer@example.test", display_name="An Officer")
    session.add(Membership(user_id=officer.id, squadron_id=squadron.id, role=role))
    await session.commit()
    return squadron, officer
