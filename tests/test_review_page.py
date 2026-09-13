"""The officer divergence review page.

`FR-ATR-10`: "divergence beyond tolerance flags the submission for officer
review rather than silently overwriting". These tests check the rendered
page, because that is the surface the requirement names, and they check the
two things that are easy to get wrong on a new route — that a pilot cannot
reach it, and that it is scoped to the squadron's own monitored systems
(`FR-TEN-02`, CLAUDE.md domain rule 7).

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import resolver
from edbgs.bgs.attribution import DIVERGENCE_TOLERANCE, attribute_tick
from edbgs.models.bgs import Tick
from edbgs.models.enums import SOURCE_RANK, ObservationSource, TickSource
from edbgs.models.galaxy import Faction, MonitoredSystem, PresenceObservation, StarSystem
from edbgs.models.identity import User
from edbgs.models.tenancy import Membership, Squadron
from identity_fixtures import make_user, sign_in

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

BASE = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SYSTEM = 4000000000001
FACTION_NAME = "Divergent Faction"


async def _seed_divergence(
    session: AsyncSession, *, gap: float, monitored: bool = True
) -> Squadron:
    """A squadron, a tick, and one cell where the two sources disagree."""
    session.add(StarSystem(system_address=SYSTEM, name="Review Test"))
    faction = Faction(name=FACTION_NAME)
    session.add(faction)
    await session.flush()

    squadron = Squadron(name="Review Wing", slug="review-wing")
    session.add(squadron)
    await session.flush()
    if monitored:
        session.add(MonitoredSystem(squadron_id=squadron.id, system_address=SYSTEM))

    first = Tick(
        window_start=BASE,
        window_end=BASE + timedelta(hours=1),
        source=TickSource.inferred,
        confidence=0.6,
    )
    second = Tick(
        window_start=BASE + timedelta(days=1),
        window_end=BASE + timedelta(days=1, hours=1),
        source=TickSource.inferred,
        confidence=0.6,
    )
    session.add_all([first, second])
    await session.flush()

    inside = BASE + timedelta(days=1, minutes=30)
    for influence, at, source in (
        (0.40, BASE + timedelta(minutes=10), ObservationSource.journal),
        (0.45, inside, ObservationSource.journal),
        (0.45 - gap, inside, ObservationSource.eddn),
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
                source=source,
                source_rank=SOURCE_RANK[source],
                parser_version=1,
            )
        )
    await session.flush()

    await resolver.resolve_tick(session, first)
    await resolver.resolve_tick(session, second)
    await attribute_tick(session, second)
    await session.commit()
    return squadron


async def _member(
    session: AsyncSession, squadron: Squadron, role: str, email: str
) -> User:
    user = await make_user(session, email)
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role=role))
    await session.commit()
    return user


class TestAccess:
    async def test_an_officer_may_review(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await _seed_divergence(ingest_db, gap=DIVERGENCE_TOLERANCE * 2)
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/squadrons/{squadron.slug}/review")

        assert page.status_code == 200
        assert FACTION_NAME in page.text

    async def test_a_pilot_may_not(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """The page names commanders whose data is under suspicion."""
        squadron = await _seed_divergence(ingest_db, gap=DIVERGENCE_TOLERANCE * 2)
        user = await _member(ingest_db, squadron, "pilot", "pilot@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/squadrons/{squadron.slug}/review")

        assert page.status_code == 404
        assert FACTION_NAME not in page.text

    async def test_a_stranger_may_not(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-TEN-02`: an officer of another squadron is not an officer here."""
        squadron = await _seed_divergence(ingest_db, gap=DIVERGENCE_TOLERANCE * 2)
        other = Squadron(name="Other Wing", slug="other-wing")
        ingest_db.add(other)
        await ingest_db.flush()
        user = await _member(ingest_db, other, "officer", "outsider@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/squadrons/{squadron.slug}/review")

        assert page.status_code == 404
        assert FACTION_NAME not in page.text


class TestContent:
    async def test_it_says_nothing_was_overwritten(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """The requirement is about *not* overwriting, so the page says so.

        An officer who reads a flag as "we threw one of these away" would
        act on it very differently.
        """
        squadron = await _seed_divergence(ingest_db, gap=DIVERGENCE_TOLERANCE * 2)
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/squadrons/{squadron.slug}/review")

        assert "Nothing has been overwritten" in page.text
        assert "not an accusation" in page.text

    async def test_an_agreeing_squadron_sees_an_empty_list(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await _seed_divergence(ingest_db, gap=DIVERGENCE_TOLERANCE / 4)
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/squadrons/{squadron.slug}/review")

        assert page.status_code == 200
        assert "Nothing is flagged" in page.text

    async def test_a_flag_in_an_unmonitored_system_is_not_shown(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """Tenancy is applied in the query layer, not by the template."""
        squadron = await _seed_divergence(
            ingest_db, gap=DIVERGENCE_TOLERANCE * 2, monitored=False
        )
        user = await _member(ingest_db, squadron, "officer", "officer@example.test")
        await sign_in(client, user.email)

        page = await client.get(f"/squadrons/{squadron.slug}/review")

        assert page.status_code == 200
        assert FACTION_NAME not in page.text
        assert "Nothing is flagged" in page.text
