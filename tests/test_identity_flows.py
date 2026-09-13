"""Phase 1 acceptance criteria, driven through the real HTTP surface.

Each test here maps to a bullet under "Phase 1 — Identity and tenancy" in
06-PLAN.md. They go through the rendered forms rather than calling services
directly, because the criteria are about what a person can and cannot do
with a browser, and because a permission enforced only in a template would
otherwise pass (CLAUDE.md: "A template that filters by squadron is a
security bug").

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.cli import create_admin
from edbgs.models.audit import AuditLog
from edbgs.models.enums import MembershipStatus, Role
from edbgs.models.identity import User
from edbgs.models.tenancy import Membership, Squadron
from identity_fixtures import (
    TEST_PASSWORD,
    copyable_from,
    csrf_from,
    make_user,
    post_form,
    sign_in,
    sign_out,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.db]

ADMIN_EMAIL = "admin@example.test"
OFFICER_EMAIL = "officer@example.test"
PILOT_EMAIL = "pilot@example.test"


async def _invitation_link(
    client: httpx.AsyncClient, slug: str, email: str, role: str
) -> str:
    """Create an invitation and return the link from the one-shot flash."""
    response = await post_form(
        client,
        f"/squadrons/{slug}/invitations",
        f"/squadrons/{slug}/invitations",
        email=email,
        role=role,
    )
    assert response.status_code == 303, response.text
    page = await client.get(f"/squadrons/{slug}/invitations")
    return copyable_from(page.text)


async def _accept_invitation(
    client: httpx.AsyncClient, link: str, display_name: str
) -> httpx.Response:
    path = link.replace("http://testserver", "")
    landing = await client.get(path)
    assert landing.status_code == 200, landing.text
    # NFR-PRIV-04: the notice is on the page the invitee must post from.
    assert "Privacy notice" in landing.text

    return await client.post(
        path,
        data={
            "csrf_token": csrf_from(landing.text),
            "display_name": display_name,
            "password": TEST_PASSWORD,
            "privacy_ack": "yes",
        },
    )


class TestBootstrapChain:
    """"A CLI-created admin can create a squadron, invite an officer, who
    invites a pilot, who logs in." (06-PLAN.md Phase 1)
    """

    async def test_admin_to_officer_to_pilot(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        assert await create_admin(ADMIN_EMAIL, "Admin", TEST_PASSWORD) == 0

        # --- the admin creates a squadron -------------------------------
        await sign_in(client, ADMIN_EMAIL)
        created = await post_form(client, "/squadrons", "/squadrons", name="Test Wing")
        assert created.status_code == 303
        assert created.headers["location"] == "/squadrons/test-wing/settings"

        # --- and invites an officer -------------------------------------
        officer_link = await _invitation_link(
            client, "test-wing", OFFICER_EMAIL, "officer"
        )
        await sign_out(client)

        accepted = await _accept_invitation(client, officer_link, "The Officer")
        assert accepted.status_code == 303
        assert accepted.headers["location"] == "/"

        # --- the officer invites a pilot --------------------------------
        pilot_link = await _invitation_link(client, "test-wing", PILOT_EMAIL, "pilot")
        await sign_out(client)

        joined = await _accept_invitation(client, pilot_link, "The Pilot")
        assert joined.status_code == 303
        await sign_out(client)

        # --- and the pilot can sign in ----------------------------------
        await sign_in(client, PILOT_EMAIL)
        dashboard = await client.get("/")
        assert dashboard.status_code == 200
        assert "Test Wing" in dashboard.text

        roles = {
            user.email: membership.role
            for membership, user in (
                await db.execute(
                    select(Membership, User).join(User, User.id == Membership.user_id)
                )
            ).all()
        }
        assert roles == {OFFICER_EMAIL: Role.officer, PILOT_EMAIL: Role.pilot}

    async def test_invitation_link_is_single_use(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        assert await create_admin(ADMIN_EMAIL, "Admin", TEST_PASSWORD) == 0
        await sign_in(client, ADMIN_EMAIL)
        await post_form(client, "/squadrons", "/squadrons", name="Test Wing")
        link = await _invitation_link(client, "test-wing", OFFICER_EMAIL, "officer")
        await sign_out(client)

        assert (await _accept_invitation(client, link, "The Officer")).status_code == 303
        await sign_out(client)

        reused = await client.get(link.replace("http://testserver", ""))
        assert reused.status_code == 409
        assert "already been used" in reused.text


class TestInvitationAuthority:
    """"An officer inviting at role `officer` is refused." (06-PLAN.md Phase 1)"""

    async def test_officer_cannot_invite_an_officer(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, officer = await _squadron_with_officer(db)

        await sign_in(client, officer.email)
        response = await post_form(
            client,
            f"/squadrons/{squadron.slug}/invitations",
            f"/squadrons/{squadron.slug}/invitations",
            email="another@example.test",
            role="officer",
        )
        assert response.status_code == 303

        page = await client.get(f"/squadrons/{squadron.slug}/invitations")
        assert "may not invite at role officer" in page.text
        assert "another@example.test" not in page.text

    async def test_the_officer_role_is_not_even_offered(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """The form offers only what the server would accept."""
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)

        page = await client.get(f"/squadrons/{squadron.slug}/invitations")
        assert '<option value="pilot">' in page.text
        assert '<option value="officer">' not in page.text


class TestTenancyIsolation:
    """"An officer of squadron A cannot see, block, or invite into squadron B
    — asserted by test, not by inspection." (06-PLAN.md Phase 1)
    """

    async def test_officer_of_a_gets_404_for_squadron_b(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron_a, officer_a = await _squadron_with_officer(db, slug="alpha")
        squadron_b, _officer_b = await _squadron_with_officer(
            db, slug="bravo", officer_email="other@example.test"
        )

        await sign_in(client, officer_a.email)

        for path in (
            f"/squadrons/{squadron_b.slug}/members",
            f"/squadrons/{squadron_b.slug}/invitations",
            f"/squadrons/{squadron_b.slug}/settings",
            f"/squadrons/{squadron_b.slug}/audit",
        ):
            response = await client.get(path)
            # 404, never 403: existence must not leak (05-API.md "Auth").
            assert response.status_code == 404, path
            assert squadron_b.name not in response.text

    async def test_officer_of_a_cannot_invite_into_b(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron_a, officer_a = await _squadron_with_officer(db, slug="alpha")
        squadron_b, _ = await _squadron_with_officer(
            db, slug="bravo", officer_email="other@example.test"
        )

        await sign_in(client, officer_a.email)
        page = await client.get(f"/squadrons/{squadron_a.slug}/invitations")
        response = await client.post(
            f"/squadrons/{squadron_b.slug}/invitations",
            data={
                "csrf_token": csrf_from(page.text),
                "email": "intruder@example.test",
                "role": "pilot",
            },
        )
        assert response.status_code == 404

        from edbgs.models.tenancy import Invitation

        invitations = (await db.execute(select(Invitation))).scalars().all()
        assert invitations == []

    async def test_officer_of_a_cannot_block_a_member_of_b(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron_a, officer_a = await _squadron_with_officer(db, slug="alpha")
        squadron_b, _ = await _squadron_with_officer(
            db, slug="bravo", officer_email="other@example.test"
        )
        pilot_b = await _add_member(db, squadron_b, PILOT_EMAIL, Role.pilot)

        await sign_in(client, officer_a.email)
        page = await client.get(f"/squadrons/{squadron_a.slug}/members")
        response = await client.post(
            f"/squadrons/{squadron_b.slug}/members/{pilot_b.id}/block",
            data={"csrf_token": csrf_from(page.text), "blocked": "true"},
        )
        assert response.status_code == 404

        membership = await db.get(Membership, (pilot_b.id, squadron_b.id))
        assert membership is not None
        await db.refresh(membership)
        assert membership.status is MembershipStatus.active


class TestBlocking:
    """"Blocking a pilot removes their access to that squadron only."
    (06-PLAN.md Phase 1)
    """

    async def test_block_scopes_to_one_squadron(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron_a, officer_a = await _squadron_with_officer(db, slug="alpha")
        squadron_b, _ = await _squadron_with_officer(
            db, slug="bravo", officer_email="other@example.test"
        )
        pilot = await _add_member(db, squadron_a, PILOT_EMAIL, Role.pilot)
        db.add(
            Membership(
                user_id=pilot.id, squadron_id=squadron_b.id, role=Role.pilot
            )
        )
        await db.commit()

        await sign_in(client, officer_a.email)
        blocked = await post_form(
            client,
            f"/squadrons/{squadron_a.slug}/members/{pilot.id}/block",
            f"/squadrons/{squadron_a.slug}/members",
            blocked="true",
        )
        assert blocked.status_code == 303
        await sign_out(client)

        await sign_in(client, PILOT_EMAIL)
        assert (await client.get(f"/squadrons/{squadron_a.slug}/members")).status_code == 404
        assert (await client.get(f"/squadrons/{squadron_b.slug}/members")).status_code == 200

        dashboard = await client.get("/")
        assert squadron_a.name not in dashboard.text
        assert squadron_b.name in dashboard.text

    async def test_unblocking_restores_access(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, officer = await _squadron_with_officer(db)
        pilot = await _add_member(db, squadron, PILOT_EMAIL, Role.pilot)

        await sign_in(client, officer.email)
        await post_form(
            client,
            f"/squadrons/{squadron.slug}/members/{pilot.id}/block",
            f"/squadrons/{squadron.slug}/members",
            blocked="true",
        )
        await post_form(
            client,
            f"/squadrons/{squadron.slug}/members/{pilot.id}/block",
            f"/squadrons/{squadron.slug}/members",
            blocked="false",
        )
        await sign_out(client)

        await sign_in(client, PILOT_EMAIL)
        assert (await client.get(f"/squadrons/{squadron.slug}/members")).status_code == 200


class TestAuditLog:
    """"Every role change and block appears in the audit log with
    before/after." (06-PLAN.md Phase 1)
    """

    async def test_role_change_and_block_are_recorded_with_before_and_after(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        assert await create_admin(ADMIN_EMAIL, "Admin", TEST_PASSWORD) == 0
        squadron, _officer = await _squadron_with_officer(db)
        pilot = await _add_member(db, squadron, PILOT_EMAIL, Role.pilot)

        await sign_in(client, ADMIN_EMAIL)
        await post_form(
            client,
            f"/squadrons/{squadron.slug}/members/{pilot.id}/role",
            f"/squadrons/{squadron.slug}/members",
            role="officer",
        )
        await post_form(
            client,
            f"/squadrons/{squadron.slug}/members/{pilot.id}/role",
            f"/squadrons/{squadron.slug}/members",
            role="pilot",
        )
        await post_form(
            client,
            f"/squadrons/{squadron.slug}/members/{pilot.id}/block",
            f"/squadrons/{squadron.slug}/members",
            blocked="true",
        )

        entries = (
            (await db.execute(select(AuditLog).order_by(AuditLog.id))).scalars().all()
        )
        by_action = [(entry.action, entry.before, entry.after) for entry in entries]

        assert ("membership.role_changed", {"role": "pilot"}, {"role": "officer"}) in by_action
        assert ("membership.role_changed", {"role": "officer"}, {"role": "pilot"}) in by_action
        assert (
            "membership.blocked",
            {"status": "active"},
            {"status": "blocked"},
        ) in by_action

        for entry in entries:
            if entry.action.startswith("membership."):
                assert entry.squadron_id == squadron.id
                assert entry.actor_user_id is not None
                assert entry.target_id == f"{squadron.id}:{pilot.id}"

    async def test_audit_log_refuses_update_and_delete(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """04-DATA-MODEL.md: "Append-only; no UPDATE/DELETE grant"."""
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError

        assert await create_admin(ADMIN_EMAIL, "Admin", TEST_PASSWORD) == 0
        entry_id = (await db.execute(select(AuditLog.id).limit(1))).scalar_one()

        with pytest.raises(DBAPIError, match="append-only"):
            await db.execute(
                text("UPDATE audit_log SET action = 'tampered' WHERE id = :id"),
                {"id": entry_id},
            )
        await db.rollback()

        with pytest.raises(DBAPIError, match="append-only"):
            await db.execute(
                text("DELETE FROM audit_log WHERE id = :id"), {"id": entry_id}
            )
        await db.rollback()

    async def test_a_pilot_cannot_reach_the_admin_audit_log(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _officer = await _squadron_with_officer(db)
        await _add_member(db, squadron, PILOT_EMAIL, Role.pilot)

        await sign_in(client, PILOT_EMAIL)
        assert (await client.get("/admin/audit")).status_code == 404
        assert (await client.get("/admin/users")).status_code == 404
        assert (await client.get(f"/squadrons/{squadron.slug}/audit")).status_code == 404


class TestPrivacyNotice:
    """"Invitation acceptance shows the privacy notice and records the
    acknowledged version and timestamp; an unacknowledged account cannot
    upload." (06-PLAN.md Phase 1, NFR-PRIV-04)
    """

    async def test_acceptance_records_version_and_timestamp(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)
        link = await _invitation_link(client, squadron.slug, PILOT_EMAIL, "pilot")
        await sign_out(client)

        accepted = await _accept_invitation(client, link, "The Pilot")
        assert accepted.status_code == 303

        pilot = (
            await db.execute(select(User).where(User.email == PILOT_EMAIL))
        ).scalar_one()
        assert pilot.privacy_notice_version is not None
        assert pilot.privacy_notice_accepted_at is not None
        # NFR-QUAL-03: every stored datetime is timezone-aware UTC.
        assert pilot.privacy_notice_accepted_at.tzinfo is not None

    async def test_acceptance_without_acknowledgement_is_refused(
        self, db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, officer = await _squadron_with_officer(db)
        await sign_in(client, officer.email)
        link = await _invitation_link(client, squadron.slug, PILOT_EMAIL, "pilot")
        await sign_out(client)

        path = link.replace("http://testserver", "")
        landing = await client.get(path)
        response = await client.post(
            path,
            data={
                "csrf_token": csrf_from(landing.text),
                "display_name": "The Pilot",
                "password": TEST_PASSWORD,
                # privacy_ack deliberately absent
            },
        )
        assert response.status_code == 303

        users = (await db.execute(select(User).where(User.email == PILOT_EMAIL))).all()
        assert users == []

        retry = await client.get(path)
        assert "acknowledge the privacy notice" in retry.text

    async def test_unacknowledged_account_is_refused_by_the_upload_gate(
        self, db: AsyncSession
    ) -> None:
        """The gate itself, since Phase 1 has nothing to upload yet.

        `privacy_acknowledged` is what the Phase 2 upload routes depend on;
        asserting it here means the rule exists before the surface it
        protects does.
        """
        from edbgs.auth.dependencies import privacy_acknowledged
        from edbgs.auth.errors import ServiceError
        from edbgs.auth.principal import Principal

        unacknowledged = await make_user(
            db, "new@example.test", acknowledged_privacy_notice=False
        )
        principal = Principal(user=unacknowledged, memberships=())

        with pytest.raises(ServiceError) as excinfo:
            await privacy_acknowledged(principal)
        assert excinfo.value.code == "forbidden"

        acknowledged = await make_user(db, "old@example.test")
        assert (
            await privacy_acknowledged(Principal(user=acknowledged, memberships=()))
            is not None
        )


# ---------------------------------------------------------------------------
# Local fixtures-as-helpers
# ---------------------------------------------------------------------------


async def _squadron_with_officer(
    session: AsyncSession,
    *,
    slug: str = "test-wing",
    officer_email: str = OFFICER_EMAIL,
) -> tuple[Squadron, User]:
    squadron = Squadron(name=slug.replace("-", " ").title(), slug=slug)
    session.add(squadron)
    await session.flush()

    officer = await make_user(session, officer_email, display_name="An Officer")
    session.add(
        Membership(user_id=officer.id, squadron_id=squadron.id, role=Role.officer)
    )
    await session.commit()
    return squadron, officer


async def _add_member(
    session: AsyncSession, squadron: Squadron, email: str, role: Role
) -> User:
    user = await make_user(session, email, display_name=email.split("@")[0])
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role=role))
    await session.commit()
    return user
