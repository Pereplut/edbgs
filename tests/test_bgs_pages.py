"""Phase 3 acceptance criteria: the pages, and what they must show.

One class per "Done when" line under "Phase 3 — System and faction views" in
06-PLAN.md, driven through the rendered pages rather than the query layer,
because the criteria are about what an officer can see.

Requires a real Postgres — marked `db`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.enums import SOURCE_RANK, ObservationSource
from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    PresenceObservation,
    StarSystem,
    Station,
)
from edbgs.models.identity import User
from edbgs.models.tenancy import Membership, Squadron
from edbgs.sources.backfill import backfill_system
from edbgs.sources.edsm import EdsmClient
from edbgs.views.base import STALE_AFTER_SECONDS
from edbgs.views.bgs import inara_faction_url, inara_system_url
from edsm_fixtures import HR_415_ADDRESS, stub_transport
from identity_fixtures import make_user, post_form, sign_in
from ingest_fixtures import make_squadron

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

SYSTEM = 1178691684707
OTHER_SYSTEM = 2557753529034


async def _seed(
    session: AsyncSession,
    *,
    slug: str = "test-wing",
    home_faction: str = "Errantry Alliance of Narvert",
    observed_at: datetime | None = None,
) -> tuple[Squadron, int]:
    """A squadron watching one system, with two factions present in it."""
    when = observed_at or datetime.now(UTC) - timedelta(hours=1)

    session.add(StarSystem(system_address=SYSTEM, name="HR 415", population=169628655))
    session.add(
        Station(
            market_id=555001,
            system_address=SYSTEM,
            name="Zeppelin Beacon",
            station_type="Coriolis",
            is_carrier=False,
            distance_ls=250.0,
            pad_large=1,
        )
    )
    session.add(
        Station(
            market_id=555002,
            system_address=SYSTEM,
            name="A Carrier",
            station_type="FleetCarrier",
            is_carrier=True,
        )
    )

    home = Faction(name=home_faction, allegiance="Independent")
    rival = Faction(name="Movement for Zoquala Future", allegiance="Federation")
    session.add_all([home, rival])
    await session.flush()

    for faction, influence, controlling in ((home, 0.59, True), (rival, 0.11, False)):
        session.add(
            PresenceObservation(
                system_address=SYSTEM,
                faction_id=faction.id,
                influence=influence,
                state="None",
                active_states=[],
                pending_states=[],
                recovering_states=[],
                happiness="$Faction_HappinessBand2;",
                is_controlling=controlling,
                observed_at=when,
                source=ObservationSource.journal,
                source_rank=SOURCE_RANK[ObservationSource.journal],
                parser_version=1,
            )
        )

    squadron = Squadron(name=slug.replace("-", " ").title(), slug=slug, home_faction_id=home.id)
    session.add(squadron)
    await session.flush()
    session.add(MonitoredSystem(squadron_id=squadron.id, system_address=SYSTEM))
    await session.commit()
    return squadron, home.id


async def _officer(
    session: AsyncSession, squadron: Squadron, email: str = "officer@example.test"
) -> User:
    user = await make_user(session, email, display_name="An Officer")
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role="officer"))
    await session.commit()
    return user


class TestSystemPage:
    """"The system page renders factions, influence, states and stations from
    ingested journal data." (06-PLAN.md Phase 3)
    """

    async def test_it_renders_factions_influence_states_and_stations(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, _home_id = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "HR 415" in page.text
        assert "Errantry Alliance of Narvert" in page.text
        assert "Movement for Zoquala Future" in page.text
        assert "59.0%" in page.text and "11.0%" in page.text
        assert "Zeppelin Beacon" in page.text
        assert "controlling" in page.text
        # `$Faction_HappinessBand2;` is a symbol; the page shows words.
        assert "Happy" in page.text
        assert "$Faction_HappinessBand2;" not in page.text

    async def test_carriers_are_hidden_unless_asked_for(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-MKT-03: carriers are excluded from default views."""
        squadron, _ = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        default = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert "A Carrier" not in default.text

        shown = await client.get(
            f"/systems/{SYSTEM}?squadron={squadron.slug}&include_carriers=true"
        )
        assert "A Carrier" in shown.text

    async def test_the_home_faction_is_distinguished(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-UI-04."""
        squadron, _ = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert "rel-home" in page.text

    async def test_every_value_shows_age_and_source(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-UI-05."""
        squadron, _ = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert "1 h ago" in page.text
        assert "journal" in page.text

    async def test_stale_data_is_marked(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        old = datetime.now(UTC) - timedelta(seconds=STALE_AFTER_SECONDS + 3600)
        squadron, _ = await _seed(ingest_db, observed_at=old)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert "stale" in page.text

    async def test_it_links_out_to_inara(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-UI-08, and `D-01`: outbound links only, never a fetch."""
        squadron, _ = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert inara_system_url(SYSTEM) in page.text

    async def test_a_system_this_squadron_does_not_monitor_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-TEN-02 — and 404, not 403, so existence does not leak."""
        squadron, _ = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        ingest_db.add(StarSystem(system_address=OTHER_SYSTEM, name="Ngalinn"))
        await ingest_db.commit()

        await sign_in(client, officer.email)
        page = await client.get(f"/systems/{OTHER_SYSTEM}?squadron={squadron.slug}")
        assert page.status_code == 404
        assert "Ngalinn" not in page.text


class TestMonitoredSystemsPage:
    """"The monitored systems page sorts by home-faction influence and by data
    age." (06-PLAN.md Phase 3)
    """

    @staticmethod
    async def _two_systems(session: AsyncSession) -> Squadron:
        squadron, home_id = await _seed(session)
        # A second system where the home faction is weaker but the data newer.
        session.add(StarSystem(system_address=OTHER_SYSTEM, name="Ngalinn"))
        await session.flush()
        session.add(MonitoredSystem(squadron_id=squadron.id, system_address=OTHER_SYSTEM))
        session.add(
            PresenceObservation(
                system_address=OTHER_SYSTEM,
                faction_id=home_id,
                influence=0.20,
                state="None",
                active_states=[],
                pending_states=[],
                recovering_states=[],
                is_controlling=False,
                observed_at=datetime.now(UTC) - timedelta(minutes=5),
                source=ObservationSource.journal,
                source_rank=SOURCE_RANK[ObservationSource.journal],
                parser_version=1,
            )
        )
        await session.commit()
        return squadron

    async def test_default_sort_is_home_faction_influence(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await self._two_systems(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems?squadron={squadron.slug}")
        assert page.status_code == 200
        # HR 415 (59%) must appear before Ngalinn (20%).
        assert page.text.index("HR 415") < page.text.index("Ngalinn")
        assert "59.0%" in page.text and "20.0%" in page.text

    async def test_sorting_by_age_puts_the_oldest_first(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await self._two_systems(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems?squadron={squadron.slug}&sort=age")
        assert page.status_code == 200
        # HR 415's data is an hour old; Ngalinn's is five minutes old.
        assert page.text.index("HR 415") < page.text.index("Ngalinn")

    async def test_it_shows_the_home_faction_rank(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await self._two_systems(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems?squadron={squadron.slug}")
        assert "Rank" in page.text

    async def test_a_squadron_without_a_home_faction_is_told_so(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await make_squadron(ingest_db, monitors={SYSTEM})
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems?squadron={squadron.slug}")
        assert "no home faction set" in page.text


class TestFactionPage:
    """"The faction page lists every monitored system where the faction is
    present." (06-PLAN.md Phase 3)
    """

    async def test_it_lists_the_systems_and_totals(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, home_id = await _seed(ingest_db)
        ingest_db.add(StarSystem(system_address=OTHER_SYSTEM, name="Ngalinn"))
        await ingest_db.flush()
        ingest_db.add(MonitoredSystem(squadron_id=squadron.id, system_address=OTHER_SYSTEM))
        ingest_db.add(
            PresenceObservation(
                system_address=OTHER_SYSTEM,
                faction_id=home_id,
                influence=0.31,
                state="Boom",
                active_states=["Boom"],
                pending_states=[],
                recovering_states=[],
                is_controlling=True,
                observed_at=datetime.now(UTC) - timedelta(minutes=10),
                source=ObservationSource.journal,
                source_rank=SOURCE_RANK[ObservationSource.journal],
                parser_version=1,
            )
        )
        await ingest_db.commit()

        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/factions/{home_id}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "HR 415" in page.text
        assert "Ngalinn" in page.text
        assert "59.0%" in page.text and "31.0%" in page.text
        assert inara_faction_url("Errantry Alliance of Narvert") in page.text

    async def test_it_excludes_systems_the_squadron_does_not_monitor(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """FR-UI-03 says "every *monitored* system"."""
        squadron, home_id = await _seed(ingest_db)
        ingest_db.add(StarSystem(system_address=OTHER_SYSTEM, name="Ngalinn"))
        await ingest_db.flush()
        ingest_db.add(
            PresenceObservation(
                system_address=OTHER_SYSTEM,
                faction_id=home_id,
                influence=0.31,
                state="None",
                active_states=[],
                pending_states=[],
                recovering_states=[],
                is_controlling=False,
                observed_at=datetime.now(UTC),
                source=ObservationSource.journal,
                source_rank=SOURCE_RANK[ObservationSource.journal],
                parser_version=1,
            )
        )
        await ingest_db.commit()

        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/factions/{home_id}?squadron={squadron.slug}")
        assert "HR 415" in page.text
        assert "Ngalinn" not in page.text


class TestAddingASystem:
    """"An officer adds a system by name and it appears with EDSM-backfilled
    influence history within one job cycle." (06-PLAN.md Phase 3)
    """

    async def test_adding_by_name_resolves_monitors_and_backfills(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await make_squadron(ingest_db, monitors=set())
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        # The route resolves through EDSM; the queue hop is exercised
        # separately, so the backfill is run directly against a stub here —
        # "within one job cycle" is what the worker provides.
        added = await post_form(
            client,
            f"/squadrons/{squadron.slug}/systems",
            f"/squadrons/{squadron.slug}/systems",
            system=str(HR_415_ADDRESS),
        )
        assert added.status_code == 303

        monitored = await ingest_db.get(MonitoredSystem, (squadron.id, HR_415_ADDRESS))
        assert monitored is not None

        result = await backfill_system(
            ingest_db,
            EdsmClient(transport=stub_transport()),
            system_address=HR_415_ADDRESS,
            system_name="HR 415",
        )
        await ingest_db.commit()
        assert result.ok and result.observations_written == 2

        page = await client.get(f"/systems/{HR_415_ADDRESS}?squadron={squadron.slug}")
        assert page.status_code == 200
        assert "Errantry Alliance of Narvert" in page.text
        assert "edsm" in page.text, "the source of every value is shown (FR-UI-05)"

    async def test_removing_stops_ingestion_and_keeps_history(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """"Removing a system stops ingestion and retains history."
        (06-PLAN.md Phase 3, `FR-MON-03`)
        """
        squadron, _ = await _seed(ingest_db)
        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        before = (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one()

        removed = await post_form(
            client,
            f"/squadrons/{squadron.slug}/systems/{SYSTEM}/remove",
            f"/squadrons/{squadron.slug}/systems",
        )
        assert removed.status_code == 303

        # Ingestion stops: the system leaves the effective filter.
        from edbgs.ingest.monitoring import load_monitored_systems

        assert SYSTEM not in await load_monitored_systems(ingest_db)

        # History is retained.
        after = (
            await ingest_db.execute(select(func.count()).select_from(PresenceObservation))
        ).scalar_one()
        assert after == before

        # `OQ-03`: hidden from the list, still reachable by direct link.
        listing = await client.get(f"/systems?squadron={squadron.slug}")
        assert "HR 415" not in listing.text

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert page.status_code == 200
        assert "no longer monitored" in page.text
        assert "59.0%" in page.text


class TestPrecedence:
    """`D-02`: journals beat EDDN beat EDSM for the same cell."""

    async def test_a_journal_observation_wins_over_a_newer_edsm_one_at_the_same_time(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron, home_id = await _seed(ingest_db)
        when = (
            await ingest_db.execute(
                select(PresenceObservation.observed_at).where(
                    PresenceObservation.faction_id == home_id
                )
            )
        ).scalar_one()

        # Same cell, same instant, lower-ranked source, different value.
        ingest_db.add(
            PresenceObservation(
                system_address=SYSTEM,
                faction_id=home_id,
                influence=0.01,
                state="None",
                active_states=[],
                pending_states=[],
                recovering_states=[],
                is_controlling=False,
                observed_at=when,
                source=ObservationSource.edsm,
                source_rank=SOURCE_RANK[ObservationSource.edsm],
                parser_version=1,
            )
        )
        await ingest_db.commit()

        officer = await _officer(ingest_db, squadron)
        await sign_in(client, officer.email)

        page = await client.get(f"/systems/{SYSTEM}?squadron={squadron.slug}")
        assert "<td>59.0%</td>" in page.text, "the journal value must win the tie"
        assert "<td>1.0%</td>" not in page.text, "the EDSM value must not appear"
        # One row per faction, not one per observation.
        assert page.text.count("Errantry Alliance of Narvert") == 1
