"""The `/api/v1` read surface: envelope, tenancy, staleness and shape.

Covers `FR-API-01` over 05-API.md's read table, and the three properties
that are easy to get right on one endpoint and wrong on the next:

- **tenancy is a predicate, not a page** (`FR-TEN-02`, domain rule 7) — a
  system, station or faction outside the caller's squadron is `404`, and
  the assertion is made on every resource that takes an id;
- **observed data carries its age** (`FR-UI-05`, 05-API.md "Pagination and
  shape": `observed_at`, `source`, `age_seconds`);
- **the visibility rule decides the activity shape**, not the caller
  (`FR-TEN-05/06`).

Driven through HTTP with a real bearer token, because what is under test is
the published surface rather than the query layer beneath it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api_fixtures import api_get, mint_token
from edbgs.bgs.resolver import RESOLVER_VERSION
from edbgs.bgs.weights import MODEL_VERSION
from edbgs.ingest.derive import PARSER_VERSION
from edbgs.models.bgs import Activity, Attribution, PresenceTick, Tick
from edbgs.models.enums import (
    SOURCE_RANK,
    ActivityType,
    ActivityUnit,
    ContributionVisibility,
    MarketSource,
    ObservationSource,
    Role,
    TickSource,
    TokenScope,
)
from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    PresenceObservation,
    StarSystem,
    Station,
)
from edbgs.models.identity import Cmdr
from edbgs.models.market import Commodity, MarketItem, MarketState
from edbgs.models.tenancy import Membership, Squadron
from identity_fixtures import make_user

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

SYSTEM = 1178691684707
OTHER_SYSTEM = 2557753529034
STATION = 555001
CARRIER = 555002
OTHER_STATION = 555003
PLATINUM = 128049152


class Seeded:
    """What `_seed` produced, so a test can name the ids it asserts on."""

    def __init__(
        self,
        squadron: Squadron,
        secret: str,
        home_faction_id: int,
        rival_faction_id: int,
        tick_id: int,
    ) -> None:
        self.squadron = squadron
        self.secret = secret
        self.home_faction_id = home_faction_id
        self.rival_faction_id = rival_faction_id
        self.tick_id = tick_id


async def _seed(
    session: AsyncSession,
    *,
    slug: str = "test-wing",
    role: Role = Role.officer,
    visibility: ContributionVisibility = ContributionVisibility.members,
    scopes: set[TokenScope] | None = None,
) -> Seeded:
    """One watched system with two factions, a tick, activity and a market.

    A second system watched by nobody is seeded alongside, because every
    tenancy assertion in this module is meaningless without data the caller
    must *not* see.
    """
    when = datetime.now(UTC) - timedelta(hours=1)

    session.add(StarSystem(system_address=SYSTEM, name="HR 415", population=169628655))
    session.add(StarSystem(system_address=OTHER_SYSTEM, name="Somewhere Else"))
    session.add(
        Station(
            market_id=STATION,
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
            market_id=CARRIER,
            system_address=SYSTEM,
            name="X9K-59Z",
            station_type="FleetCarrier",
            is_carrier=True,
        )
    )
    session.add(
        Station(
            market_id=OTHER_STATION,
            system_address=OTHER_SYSTEM,
            name="Hidden Dock",
            station_type="Coriolis",
            is_carrier=False,
            pad_large=1,
        )
    )

    home = Faction(name="Errantry Alliance of Narvert", allegiance="Independent")
    rival = Faction(name="Movement for Zoquala Future", allegiance="Federation")
    unseen = Faction(name="Nobody Watches Us", allegiance="Empire")
    session.add_all([home, rival, unseen])
    await session.flush()

    for faction, influence, controlling in ((home, 0.59, True), (rival, 0.11, False)):
        session.add(
            PresenceObservation(
                system_address=SYSTEM,
                faction_id=faction.id,
                influence=influence,
                state="Boom" if controlling else "None",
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
    # Present only in the system nobody watches: it must never be reachable.
    session.add(
        PresenceObservation(
            system_address=OTHER_SYSTEM,
            faction_id=unseen.id,
            influence=0.5,
            state="None",
            active_states=[],
            pending_states=[],
            recovering_states=[],
            is_controlling=True,
            observed_at=when,
            source=ObservationSource.journal,
            source_rank=SOURCE_RANK[ObservationSource.journal],
            parser_version=1,
        )
    )

    tick = Tick(
        window_start=when - timedelta(hours=2),
        window_end=when - timedelta(hours=1),
        source=TickSource.inferred,
        confidence=0.6,
        systems_agreeing=3,
    )
    session.add(tick)
    await session.flush()

    session.add(
        PresenceTick(
            tick_id=tick.id,
            system_address=SYSTEM,
            faction_id=home.id,
            influence=0.59,
            influence_delta=0.02,
            state="Boom",
            is_controlling=True,
            resolved_source=ObservationSource.journal,
            resolver_version=RESOLVER_VERSION,
        )
    )
    session.add(
        Attribution(
            tick_id=tick.id,
            system_address=SYSTEM,
            faction_id=home.id,
            observed_delta=0.02,
            explained_score=12.5,
            residual=0.004,
            activity_count=2,
            model_version=MODEL_VERSION,
        )
    )

    cmdr = Cmdr(fid="F1234567", name="Hadfield")
    session.add(cmdr)
    await session.flush()
    session.add(
        Activity(
            cmdr_id=cmdr.id,
            tick_id=tick.id,
            system_address=SYSTEM,
            activity_type=ActivityType.bounty_redeemed,
            unit=ActivityUnit.credits,
            magnitude=250_000.0,
            beneficiary_faction_id=home.id,
            harmed_faction_id=rival.id,
            occurred_at=when - timedelta(minutes=90),
            parser_version=PARSER_VERSION,
        )
    )

    session.add(
        Commodity(
            id=PLATINUM,
            symbol="$platinum_name;",
            name="Platinum",
            category_symbol="$MARKET_category_metals;",
            category="Metals",
        )
    )
    await session.flush()
    # `market_item` references `market_state`, so the snapshots exist before
    # their lines do.
    for market_id in (STATION, OTHER_STATION):
        session.add(
            MarketState(
                market_id=market_id,
                captured_at=when,
                source=MarketSource.journal,
                item_count=1,
            )
        )
    await session.flush()
    for market_id in (STATION, OTHER_STATION):
        session.add(
            MarketItem(
                market_id=market_id,
                commodity_id=PLATINUM,
                buy_price=0,
                sell_price=54_622 if market_id == STATION else 99_999,
                mean_price=55_505,
                stock=0,
                demand=25_260,
                demand_bracket=3,
                is_consumer=True,
            )
        )

    squadron = Squadron(
        name=slug.replace("-", " ").title(),
        slug=slug,
        home_faction_id=home.id,
        contribution_visibility=visibility,
    )
    session.add(squadron)
    await session.flush()
    session.add(MonitoredSystem(squadron_id=squadron.id, system_address=SYSTEM))

    user = await make_user(session, f"{slug}-pilot@example.test")
    session.add(Membership(user_id=user.id, squadron_id=squadron.id, role=role))
    await session.commit()

    secret = await mint_token(
        session, user, scopes=scopes if scopes is not None else {TokenScope.read}
    )
    return Seeded(squadron, secret, home.id, rival.id, tick.id)


class TestEnvelope:
    """05-API.md "Pagination and shape"."""

    async def test_a_list_is_an_envelope_with_meta(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(client, "/systems", seeded.secret)

        assert response.status_code == 200
        body = response.json()
        assert set(body) == {"data", "next_cursor", "meta"}
        assert body["meta"]["squadron"] == seeded.squadron.slug
        assert body["meta"]["generated_at"]
        assert body["next_cursor"] is None

    async def test_a_single_object_has_no_cursor(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        body = (
            await api_get(client, f"/systems/{SYSTEM}", seeded.secret)
        ).json()

        assert set(body) == {"data", "meta"}


class TestSystems:
    async def test_it_lists_the_monitored_system_with_home_influence(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (await api_get(client, "/systems", seeded.secret)).json()["data"]

        assert [row["system_address"] for row in rows] == [SYSTEM]
        row = rows[0]
        assert row["name"] == "HR 415"
        # A fraction, not a percentage — the journal's own units.
        assert row["home_faction_influence"] == pytest.approx(0.59)
        assert row["home_faction_rank"] == 1
        assert row["faction_count"] == 2
        assert row["age_seconds"] > 0

    async def test_an_unwatched_system_is_never_listed(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (await api_get(client, "/systems", seeded.secret)).json()["data"]

        assert OTHER_SYSTEM not in {row["system_address"] for row in rows}

    async def test_an_unwatched_system_is_not_found_by_address(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-TEN-02`: 404, never 403 — a 403 confirms it is monitored."""
        seeded = await _seed(ingest_db)

        response = await api_get(client, f"/systems/{OTHER_SYSTEM}", seeded.secret)

        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"
        assert "Somewhere Else" not in response.text

    async def test_the_detail_carries_header_presences_stations_conflicts(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """05-API.md: "Header, current presences, stations, conflicts"."""
        seeded = await _seed(ingest_db)

        data = (
            await api_get(client, f"/systems/{SYSTEM}", seeded.secret)
        ).json()["data"]

        assert data["system"]["name"] == "HR 415"
        assert data["system"]["population"] == 169628655
        assert data["system"]["is_monitored"] is True
        assert {row["faction_name"] for row in data["presences"]} == {
            "Errantry Alliance of Narvert",
            "Movement for Zoquala Future",
        }
        assert [station["name"] for station in data["stations"]] == ["Zeppelin Beacon"]
        assert data["conflicts"] == []

    async def test_carriers_are_excluded_from_stations_by_default(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-MKT-03`: excluded from default views."""
        seeded = await _seed(ingest_db)

        default = (
            await api_get(client, f"/systems/{SYSTEM}", seeded.secret)
        ).json()["data"]
        included = (
            await api_get(
                client, f"/systems/{SYSTEM}", seeded.secret, include_carriers="true"
            )
        ).json()["data"]

        assert "X9K-59Z" not in {s["name"] for s in default["stations"]}
        assert "X9K-59Z" in {s["name"] for s in included["stations"]}

    async def test_every_presence_carries_its_age_and_source(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-UI-05`: "so any client can apply its own staleness rule"."""
        seeded = await _seed(ingest_db)

        data = (
            await api_get(client, f"/systems/{SYSTEM}", seeded.secret)
        ).json()["data"]

        for presence in data["presences"]:
            assert presence["observed_at"]
            assert presence["source"] == "journal"
            assert presence["age_seconds"] > 0

    async def test_the_state_filter_narrows_the_list(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        boom = (
            await api_get(client, "/systems", seeded.secret, state="Boom")
        ).json()["data"]
        war = (
            await api_get(client, "/systems", seeded.secret, state="War")
        ).json()["data"]

        assert [row["system_address"] for row in boom] == [SYSTEM]
        assert war == []

    async def test_a_page_full_of_rows_offers_a_cursor(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A monitored list long enough to page does page."""
        seeded = await _seed(ingest_db)
        for index in range(3):
            address = 9_000_000 + index
            ingest_db.add(StarSystem(system_address=address, name=f"Filler {index}"))
            ingest_db.add(
                MonitoredSystem(
                    squadron_id=seeded.squadron.id, system_address=address
                )
            )
        await ingest_db.commit()

        first = (
            await api_get(client, "/systems", seeded.secret, limit=2)
        ).json()
        assert len(first["data"]) == 2
        assert first["next_cursor"] is not None

        second = (
            await api_get(
                client, "/systems", seeded.secret, limit=2, cursor=first["next_cursor"]
            )
        ).json()
        assert len(second["data"]) == 2
        first_ids = {row["system_address"] for row in first["data"]}
        assert first_ids.isdisjoint({row["system_address"] for row in second["data"]})


class TestInfluenceSeries:
    async def test_it_returns_the_per_tick_value_and_delta(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (
            await api_get(client, f"/systems/{SYSTEM}/influence", seeded.secret)
        ).json()["data"]

        assert len(rows) == 1
        point = rows[0]
        assert point["tick_id"] == seeded.tick_id
        assert point["faction_id"] == seeded.home_faction_id
        assert point["influence"] == pytest.approx(0.59)
        assert point["influence_delta"] == pytest.approx(0.02)
        assert point["resolved_source"] == "journal"

    async def test_a_faction_filter_narrows_the_series(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (
            await api_get(
                client,
                f"/systems/{SYSTEM}/influence",
                seeded.secret,
                faction=seeded.rival_faction_id,
            )
        ).json()["data"]

        assert rows == []

    async def test_a_backwards_range_is_refused(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(
            client,
            f"/systems/{SYSTEM}/influence",
            seeded.secret,
            **{"from": "2026-02-01T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "validation_failed"

    async def test_an_unwatched_system_has_no_series(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(
            client, f"/systems/{OTHER_SYSTEM}/influence", seeded.secret
        )

        assert response.status_code == 404


class TestActivityVisibility:
    """`FR-TEN-05/06`: the shape is the answer, decided by the setting."""

    async def test_a_member_visible_squadron_names_cmdrs(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(
            ingest_db, visibility=ContributionVisibility.members, role=Role.pilot
        )

        data = (
            await api_get(client, f"/systems/{SYSTEM}/activity", seeded.secret)
        ).json()["data"]

        assert data["visibility"] == "members"
        assert data["includes_cmdr_names"] is True
        assert [row["cmdr_name"] for row in data["rows"]] == ["Hadfield"]
        assert data["totals"] == []

    async def test_an_aggregate_only_squadron_names_nobody(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(
            ingest_db,
            visibility=ContributionVisibility.aggregate_only,
            role=Role.officer,
        )

        response = await api_get(
            client, f"/systems/{SYSTEM}/activity", seeded.secret
        )
        data = response.json()["data"]

        assert data["includes_cmdr_names"] is False
        assert data["rows"] == []
        assert data["totals"][0]["activity_type"] == "bounty_redeemed"
        assert data["totals"][0]["total"] == pytest.approx(250_000.0)
        # Not merely absent from the rows: absent from the response.
        assert "Hadfield" not in response.text

    async def test_a_pilot_sees_totals_where_an_officer_sees_rows(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        pilot = await _seed(
            ingest_db,
            slug="officers-only",
            visibility=ContributionVisibility.officers,
            role=Role.pilot,
        )

        data = (
            await api_get(client, f"/systems/{SYSTEM}/activity", pilot.secret)
        ).json()["data"]

        assert data["includes_cmdr_names"] is False
        assert data["rows"] == []


class TestFactions:
    async def test_it_searches_within_monitored_data_only(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (await api_get(client, "/factions", seeded.secret)).json()["data"]

        names = {row["name"] for row in rows}
        assert "Errantry Alliance of Narvert" in names
        # Present only in the system nobody watches.
        assert "Nobody Watches Us" not in names

    async def test_the_search_term_filters_by_name(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (
            await api_get(client, "/factions", seeded.secret, search="Zoquala")
        ).json()["data"]

        assert [row["name"] for row in rows] == ["Movement for Zoquala Future"]

    async def test_a_faction_reports_its_rank_per_system(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        data = (
            await api_get(
                client, f"/factions/{seeded.home_faction_id}", seeded.secret
            )
        ).json()["data"]

        assert data["name"] == "Errantry Alliance of Narvert"
        assert len(data["systems"]) == 1
        assert data["systems"][0]["rank"] == 1
        assert data["systems"][0]["is_controlling"] is True
        assert data["systems"][0]["age_seconds"] > 0

    async def test_a_faction_outside_monitored_data_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """The row exists; saying so would confirm another squadron saw it."""
        seeded = await _seed(ingest_db)
        unseen = (
            await api_get(client, "/factions", seeded.secret, search="Nobody")
        ).json()["data"]
        assert unseen == []

        # Ids are sequential in the fixture; the unseen faction is the third.
        response = await api_get(
            client, f"/factions/{seeded.rival_faction_id + 1}", seeded.secret
        )

        assert response.status_code == 404


class TestMarket:
    async def test_a_station_returns_its_commodity_table(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        data = (
            await api_get(client, f"/stations/{STATION}", seeded.secret)
        ).json()["data"]

        assert data["name"] == "Zeppelin Beacon"
        assert data["has_market"] is True
        assert data["flags_known"] is True
        assert data["source"] == "journal"
        assert data["age_seconds"] > 0
        assert len(data["commodities"]) == 1
        line = data["commodities"][0]
        assert line["commodity_id"] == PLATINUM
        assert line["name"] == "Platinum"
        assert line["sell_price"] == 54_622

    async def test_a_station_in_an_unwatched_system_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(client, f"/stations/{OTHER_STATION}", seeded.secret)

        assert response.status_code == 404
        assert "Hidden Dock" not in response.text

    async def test_a_search_by_commodity_id_finds_the_buyer(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        rows = (
            await api_get(
                client, "/market/search", seeded.secret, commodity=PLATINUM, mode="sell"
            )
        ).json()["data"]

        assert [row["station_name"] for row in rows] == ["Zeppelin Beacon"]
        assert rows[0]["price"] == 54_622
        assert rows[0]["age_seconds"] > 0
        # The 99,999 seller sits in a system nobody watches.
        assert 99_999 not in {row["price"] for row in rows}

    async def test_a_search_needs_a_commodity(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(client, "/market/search", seeded.secret)

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "validation_failed"

    async def test_an_ambiguous_term_returns_the_candidates(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """A machine client has no "which one?" page, so it gets the ids."""
        seeded = await _seed(ingest_db)
        ingest_db.add(
            Commodity(
                id=128049154,
                symbol="$gold_name;",
                name="Gold",
                category_symbol="$MARKET_category_metals;",
                category="Metals",
            )
        )
        await ingest_db.commit()

        response = await api_get(client, "/market/search", seeded.secret, q="Metals")

        assert response.status_code == 400
        details = response.json()["error"]["details"]
        assert {row["commodity_id"] for row in details["candidates"]} == {
            PLATINUM,
            128049154,
        }


class TestTicks:
    async def test_it_lists_ticks_with_source_and_confidence(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """05-API.md: "includes `source` and `confidence`"."""
        seeded = await _seed(ingest_db)

        rows = (await api_get(client, "/ticks", seeded.secret)).json()["data"]

        assert [row["id"] for row in rows] == [seeded.tick_id]
        assert rows[0]["source"] == "inferred"
        assert rows[0]["confidence"] == pytest.approx(0.6)
        # Inferred, so provisional: the window is a bound, not an instant.
        # An `api_confirmed` tick is the other case (`D-35`).
        assert rows[0]["is_provisional"] is True
        assert rows[0]["systems_agreeing"] == 3

    async def test_attribution_separates_the_ordinal_score_from_influence(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-ATR-08`, domain rule 8: the score is not an influence value."""
        seeded = await _seed(ingest_db)

        rows = (
            await api_get(
                client, f"/ticks/{seeded.tick_id}/attribution", seeded.secret
            )
        ).json()["data"]

        assert len(rows) == 1
        row = rows[0]
        assert row["observed_delta"] == pytest.approx(0.02)
        assert row["explained_score"] == pytest.approx(12.5)
        assert row["residual"] == pytest.approx(0.004)
        assert row["faction_name"] == "Errantry Alliance of Narvert"
        assert row["system_name"] == "HR 415"
        assert row["model_version"] == MODEL_VERSION

    async def test_an_unknown_tick_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(client, "/ticks/999999/attribution", seeded.secret)

        assert response.status_code == 404

    async def test_attribution_is_scoped_to_visible_systems(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        seeded = await _seed(ingest_db)

        response = await api_get(
            client,
            f"/ticks/{seeded.tick_id}/attribution",
            seeded.secret,
            system=OTHER_SYSTEM,
        )

        assert response.status_code == 404


class TestCrossSquadronTenancy:
    async def test_a_token_cannot_read_another_squadrons_slug(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """05-API.md "Squadron context": 404, never 403.

        The second squadron is built by hand rather than by seeding twice:
        a faction name and a `SystemAddress` are unique, which is the point
        — two squadrons watch the same galaxy, and tenancy is what separates
        their *views* of it, not their data.
        """
        seeded = await _seed(ingest_db)

        other = Squadron(name="Other Wing", slug="other-wing")
        ingest_db.add(other)
        await ingest_db.flush()
        ingest_db.add(
            MonitoredSystem(squadron_id=other.id, system_address=SYSTEM)
        )
        stranger = await make_user(ingest_db, "stranger@example.test")
        ingest_db.add(
            Membership(user_id=stranger.id, squadron_id=other.id, role=Role.pilot)
        )
        await ingest_db.commit()

        response = await api_get(
            client, "/systems", seeded.secret, squadron=other.slug
        )

        assert response.status_code == 404
        assert response.json()["error"]["code"] == "not_found"

    async def test_each_token_reads_its_own_squadrons_view(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """Same system, two squadrons: each sees it under its own home faction."""
        seeded = await _seed(ingest_db)

        other = Squadron(name="Other Wing", slug="other-wing")
        ingest_db.add(other)
        await ingest_db.flush()
        ingest_db.add(
            MonitoredSystem(squadron_id=other.id, system_address=SYSTEM)
        )
        stranger = await make_user(ingest_db, "stranger@example.test")
        ingest_db.add(
            Membership(user_id=stranger.id, squadron_id=other.id, role=Role.pilot)
        )
        await ingest_db.commit()
        stranger_secret = await mint_token(ingest_db, stranger)

        mine = (await api_get(client, "/systems", seeded.secret)).json()
        theirs = (await api_get(client, "/systems", stranger_secret)).json()

        assert mine["meta"]["squadron"] == seeded.squadron.slug
        assert theirs["meta"]["squadron"] == "other-wing"
        # The squadron with no home faction set has no home influence to show.
        assert mine["data"][0]["home_faction_influence"] == pytest.approx(0.59)
        assert theirs["data"][0]["home_faction_influence"] is None
