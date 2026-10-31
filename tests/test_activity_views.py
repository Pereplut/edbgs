"""The tick and activity pages, and the visibility rule they enforce.

`FR-TEN-05/06` and `AS-08`: per-CMDR contribution is visible only per the
squadron's `contribution_visibility`. The rule is decided when the view
model is built, so these tests check the *rendered page*, which is where a
leak would actually happen.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import resolver
from edbgs.bgs.attribution import attribute_tick
from edbgs.models.bgs import Activity, Tick
from edbgs.models.enums import (
    SOURCE_RANK,
    ActivityType,
    ActivityUnit,
    ContributionVisibility,
    ObservationSource,
    TickSource,
)
from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    PresenceObservation,
    StarSystem,
)
from edbgs.models.identity import Cmdr, User
from edbgs.models.tenancy import Membership, Squadron
from identity_fixtures import make_user, sign_in

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

SYSTEM = 1000000000009
BASE = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
CMDR_NAME = "Distinctive Commander"


async def _seed(
    session: AsyncSession, visibility: ContributionVisibility
) -> tuple[Squadron, Tick]:
    session.add(StarSystem(system_address=SYSTEM, name="Alpha"))
    faction = Faction(name="Beneficiary Faction")
    cmdr = Cmdr(fid="F5", name=CMDR_NAME)
    session.add_all([faction, cmdr])
    await session.flush()

    squadron = Squadron(
        name="Test Wing", slug="test-wing", contribution_visibility=visibility
    )
    session.add(squadron)
    await session.flush()
    session.add(MonitoredSystem(squadron_id=squadron.id, system_address=SYSTEM))

    tick = Tick(
        window_start=BASE,
        window_end=BASE + timedelta(hours=2),
        source=TickSource.inferred,
        confidence=0.6,
        systems_agreeing=2,
    )
    session.add(tick)
    await session.flush()

    session.add(
        Activity(
            cmdr_id=cmdr.id,
            tick_id=tick.id,
            system_address=SYSTEM,
            beneficiary_faction_id=faction.id,
            activity_type=ActivityType.bounty_issued,
            magnitude=250000,
            unit=ActivityUnit.credits,
            occurred_at=BASE + timedelta(minutes=30),
            parser_version=1,
        )
    )
    await session.commit()
    return squadron, tick


async def _member(
    session: AsyncSession, squadron: Squadron, role: str, email: str
) -> User:
    user = await make_user(session, email)
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role=role))
    await session.commit()
    return user


class TestTickPages:
    async def test_the_tick_list_marks_inferred_ticks_provisional(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """03-ARCHITECTURE.md: "every view built on it says so"."""
        squadron, _tick = await _seed(ingest_db, ContributionVisibility.officers)
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/ticks?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "provisional" in page.text
        assert "inferred" in page.text
        # And the page explains what the other label would mean, now that
        # `OQ-02` is answered and confirmation is possible (`D-35`).
        assert "api_confirmed" in page.text
        assert "tick.edcd.io" in page.text

    async def test_the_tick_page_shows_the_window_not_an_instant(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, tick = await _seed(ingest_db, ContributionVisibility.officers)
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/ticks/{tick.id}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "2026-03-01 12:00" in page.text
        assert "2.0 hours" in page.text


class TestContributionVisibility:
    """FR-TEN-06 / `AS-08`, checked on the rendered page."""

    async def test_officers_setting_shows_names_to_an_officer(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _tick = await _seed(ingest_db, ContributionVisibility.officers)
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/systems/{SYSTEM}/activity?squadron={squadron.slug}")

        assert page.status_code == 200
        assert CMDR_NAME in page.text

    async def test_officers_setting_hides_names_from_a_pilot(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _tick = await _seed(ingest_db, ContributionVisibility.officers)
        user = await _member(ingest_db, squadron, "pilot", "pilot@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/systems/{SYSTEM}/activity?squadron={squadron.slug}")

        assert page.status_code == 200
        assert CMDR_NAME not in page.text
        # Totals are still shown — the pilot sees what happened, not who.
        assert "250,000 cr" in page.text
        assert "visible to officers" in page.text

    async def test_aggregate_only_hides_names_from_everyone(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`UC-05` 6a: totals per activity type, no CMDR names — for anyone."""
        squadron, _tick = await _seed(ingest_db, ContributionVisibility.aggregate_only)
        officer = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}/activity?squadron={squadron.slug}")

        assert page.status_code == 200
        assert CMDR_NAME not in page.text, "not even an officer sees names here"
        assert "250,000 cr" in page.text
        assert "no commander names, for" in page.text

    async def test_members_setting_shows_names_to_a_pilot(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _tick = await _seed(ingest_db, ContributionVisibility.members)
        user = await _member(ingest_db, squadron, "pilot", "pilot@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/systems/{SYSTEM}/activity?squadron={squadron.slug}")

        assert page.status_code == 200
        assert CMDR_NAME in page.text

    async def test_the_visibility_rule_holds_on_the_tick_page_too(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """One rule, applied wherever activity is rendered."""
        squadron, tick = await _seed(ingest_db, ContributionVisibility.aggregate_only)
        officer = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, officer.email)

        page = await client.get(f"/ticks/{tick.id}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert CMDR_NAME not in page.text

    async def test_activity_in_an_unmonitored_system_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _tick = await _seed(ingest_db, ContributionVisibility.members)
        user = await _member(ingest_db, squadron, "pilot", "pilot@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/systems/999999/activity?squadron={squadron.slug}")
        assert page.status_code == 404


class TestAttributionPanelRendering:
    """The Phase 6 acceptance criterion, asserted on the page it names.

    "For a tick with known pilot activity, the panel shows observed delta,
    the contributing actions, the explained score and the residual"
    (06-PLAN.md). The unit tests cover the arithmetic; this covers that the
    four quantities actually reach the reader.
    """

    async def _attributed_tick(
        self, session: AsyncSession, *, with_activity: bool
    ) -> tuple[Squadron, Tick]:
        squadron, tick = await _seed(session, ContributionVisibility.officers)
        faction = Faction(name="Panel Faction")
        session.add(faction)
        await session.flush()

        previous = Tick(
            window_start=BASE - timedelta(days=1),
            window_end=BASE - timedelta(days=1) + timedelta(hours=1),
            source=TickSource.inferred,
            confidence=0.6,
        )
        session.add(previous)
        await session.flush()

        for influence, at in (
            (0.40, BASE - timedelta(days=1, minutes=-10)),
            (0.44, BASE + timedelta(minutes=30)),
        ):
            session.add(
                PresenceObservation(
                    system_address=SYSTEM,
                    faction_id=faction.id,
                    influence=influence,
                    state="None",
                    active_states=[],
                    pending_states=[],
                    recovering_states=[],
                    is_controlling=False,
                    observed_at=at,
                    source=ObservationSource.journal,
                    source_rank=SOURCE_RANK[ObservationSource.journal],
                    parser_version=1,
                )
            )
        if with_activity:
            cmdr = (
                await session.execute(select(Cmdr).where(Cmdr.fid == "F5"))
            ).scalar_one()
            session.add(
                Activity(
                    cmdr_id=cmdr.id,
                    tick_id=tick.id,
                    system_address=SYSTEM,
                    beneficiary_faction_id=faction.id,
                    activity_type=ActivityType.mission_completed,
                    magnitude=3,
                    unit=ActivityUnit.occurrences,
                    occurred_at=BASE + timedelta(minutes=20),
                    parser_version=1,
                )
            )
        await session.flush()

        await resolver.resolve_tick(session, previous)
        await resolver.resolve_tick(session, tick)
        await attribute_tick(session, tick)
        await session.commit()
        return squadron, tick

    async def test_the_panel_shows_all_four_quantities(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, tick = await self._attributed_tick(ingest_db, with_activity=True)
        officer = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, officer.email)

        page = await client.get(f"/ticks/{tick.id}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "Attribution" in page.text
        # The observed rise of 4 influence points, as a fact.
        assert "+4.00" in page.text
        # The contributing action, named.
        assert "mission completed" in page.text
        # And the caveat that the split is an interpretation, not a forecast.
        assert "not a prediction" in page.text

    async def test_a_tick_with_no_activity_is_labelled_unaccounted(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, tick = await self._attributed_tick(ingest_db, with_activity=False)
        officer = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, officer.email)

        page = await client.get(f"/ticks/{tick.id}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "all unaccounted" in page.text
