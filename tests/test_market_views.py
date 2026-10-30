"""The station page and the commodity search, through the real HTTP surface.

Covers the rendering halves of `FR-MKT-03`, `FR-MKT-04` and `FR-MKT-05`, and
the tenancy rule that guards both (`FR-TEN-02`, CLAUDE.md domain rule 7): a
station in a system the caller's squadron does not monitor is **not found**,
never forbidden.

These go through `client` rather than calling the view models directly,
because what is under test is the page a pilot sees — including that the
carrier tag is on it, that the staleness warning appears, and that a
squadron cannot reach another squadron's market data by guessing a
`MarketID`.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.enums import MarketSource
from edbgs.models.galaxy import MonitoredSystem, StarSystem, Station
from edbgs.models.market import Commodity, MarketItem, MarketState
from edbgs.models.tenancy import Membership, Squadron
from identity_fixtures import make_user, sign_in

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

SYSTEM = 1178691684707
UNWATCHED_SYSTEM = 2557753529034

CORIOLIS = 555001
CARRIER = 555002
ELSEWHERE = 555003

PLATINUM = 128049152
GOLD = 128049154


async def _seed(
    session: AsyncSession,
    *,
    slug: str = "test-wing",
    captured_at: datetime | None = None,
    source: MarketSource = MarketSource.journal,
) -> Squadron:
    """One watched system with a station, a carrier, and a market on each.

    A third station sits in a system nobody watches, which is what the
    tenancy assertions need in order to mean anything.
    """
    when = captured_at or datetime.now(UTC) - timedelta(hours=2)

    session.add(StarSystem(system_address=SYSTEM, name="HR 415"))
    session.add(StarSystem(system_address=UNWATCHED_SYSTEM, name="Somewhere Else"))
    session.add(
        Station(
            market_id=CORIOLIS,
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
            market_id=ELSEWHERE,
            system_address=UNWATCHED_SYSTEM,
            name="Hidden Dock",
            station_type="Coriolis",
            is_carrier=False,
            pad_large=1,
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
    session.add(
        Commodity(
            id=GOLD,
            symbol="$gold_name;",
            name="Gold",
            category_symbol="$MARKET_category_metals;",
            category="Metals",
        )
    )
    await session.flush()

    for market_id in (CORIOLIS, CARRIER, ELSEWHERE):
        session.add(
            MarketState(
                market_id=market_id,
                captured_at=when,
                source=source,
                item_count=2,
            )
        )
    await session.flush()

    for market_id, sell in ((CORIOLIS, 54622), (CARRIER, 60000), (ELSEWHERE, 99999)):
        # Platinum: demand only, so it answers "where do I sell".
        session.add(
            MarketItem(
                market_id=market_id,
                commodity_id=PLATINUM,
                buy_price=0,
                sell_price=sell,
                mean_price=55505,
                stock=0,
                demand=25260,
                demand_bracket=3,
                is_consumer=True,
            )
        )
        # Gold: stock only, so it answers "where do I buy".
        session.add(
            MarketItem(
                market_id=market_id,
                commodity_id=GOLD,
                buy_price=45263,
                sell_price=44707,
                mean_price=47113,
                stock=109483,
                demand=0,
                stock_bracket=1,
                is_producer=True,
            )
        )

    squadron = Squadron(name=slug.replace("-", " ").title(), slug=slug)
    session.add(squadron)
    await session.flush()
    session.add(MonitoredSystem(squadron_id=squadron.id, system_address=SYSTEM))
    await session.commit()
    return squadron


async def _pilot(
    session: AsyncSession, squadron: Squadron, email: str = "pilot@example.test"
) -> None:
    user = await make_user(session, email, display_name="A Pilot")
    session.add(
        Membership(user_id=user.id, squadron_id=squadron.id, role="pilot")
    )
    await session.commit()


class TestStationPage:
    """"A station page lists the full commodity table with staleness shown."
    (`FR-MKT-04`)
    """

    async def test_it_renders_the_commodity_table(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/stations/{CORIOLIS}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "Zeppelin Beacon" in page.text
        assert "Platinum" in page.text
        assert "Gold" in page.text
        assert "54,622" in page.text
        assert "25,260" in page.text
        # Display text, never the symbol (domain rule 11).
        assert "$platinum_name;" not in page.text

    async def test_a_carrier_page_says_so(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-MKT-03`: stored and flagged, not hidden from its own page."""
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/stations/{CARRIER}?squadron={squadron.slug}")

        assert page.status_code == 200
        assert "fleet carrier" in page.text.lower()

    async def test_a_stale_market_is_marked(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-UI-05`: stale data is visually marked, and says how old it is."""
        squadron = await _seed(
            ingest_db, captured_at=datetime.now(UTC) - timedelta(days=9)
        )
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/stations/{CORIOLIS}?squadron={squadron.slug}")

        assert "9 d ago" in page.text
        assert "stale" in page.text

    async def test_an_eddn_snapshot_does_not_claim_producer_flags(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`D-31`: `commodity/3` carries no flags, so the column is omitted."""
        squadron = await _seed(ingest_db, source=MarketSource.eddn)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/stations/{CORIOLIS}?squadron={squadron.slug}")

        # The gated column is the claim; the paragraph explaining its absence
        # necessarily uses the word, so assert on the header, not the word.
        assert "<th>Economy</th>" not in page.text
        collapsed = " ".join(page.text.split())
        assert "does not report whether the station produces" in collapsed

    async def test_a_station_outside_the_squadron_is_not_found(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-TEN-02`: 404, never 403 — a 403 confirms it exists."""
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/stations/{ELSEWHERE}?squadron={squadron.slug}")

        assert page.status_code == 404
        assert "Hidden Dock" not in page.text


class TestCommoditySearchPage:
    """"Commodity search returns sellers and buyers across monitored systems
    with age shown." (`FR-MKT-05`, `UC-10`)
    """

    async def test_selling_lists_a_station_that_wants_it(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(
            f"/market?squadron={squadron.slug}&q=Platinum&mode=sell"
        )

        assert page.status_code == 200
        assert "Zeppelin Beacon" in page.text
        assert "54,622" in page.text
        assert "2 h ago" in page.text

    async def test_buying_lists_a_station_that_stocks_it(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/market?squadron={squadron.slug}&q=Gold&mode=buy")

        assert "Zeppelin Beacon" in page.text
        assert "45,263" in page.text

    async def test_carriers_are_excluded_by_default(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """`FR-MKT-03`. The carrier pays more, so it would top the list."""
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        default = await client.get(
            f"/market?squadron={squadron.slug}&q=Platinum&mode=sell"
        )
        included = await client.get(
            f"/market?squadron={squadron.slug}&q=Platinum&mode=sell"
            f"&include_carriers=true"
        )

        assert "X9K-59Z" not in default.text
        assert "X9K-59Z" in included.text

    async def test_an_unmonitored_system_never_appears(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """Tenancy is a predicate in the query, not a condition in the page."""
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(
            f"/market?squadron={squadron.slug}&q=Platinum&mode=sell"
        )

        assert "Hidden Dock" not in page.text
        assert "99,999" not in page.text

    async def test_an_ambiguous_term_offers_a_choice(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        """Two commodities share a category word; guessing would misdirect."""
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/market?squadron={squadron.slug}&q=Metals")

        assert "Which one?" in page.text
        assert "Platinum" in page.text
        assert "Gold" in page.text

    async def test_an_unknown_term_says_so(
        self, ingest_db: AsyncSession, client: httpx.AsyncClient
    ) -> None:
        squadron = await _seed(ingest_db)
        await _pilot(ingest_db, squadron)
        await sign_in(client, "pilot@example.test")

        page = await client.get(f"/market?squadron={squadron.slug}&q=Unobtanium")

        assert page.status_code == 200
        assert "Nothing matched" in page.text
