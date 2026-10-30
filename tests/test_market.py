"""Phase 7 parsing and ingestion, one class per acceptance criterion.

The `db`-marked classes map to "Done when" lines under "Phase 7 — Market" in
06-PLAN.md. The classes above them need no database: parsing, symbol
normalisation and the localisation invariant are properties of pure
functions, and testing them through Postgres would only make them slower to
run and harder to read.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.market.eddn import CommodityIndex, snapshot_from_commodity_message
from edbgs.market.ingest import MarketIngestResult, apply_snapshot
from edbgs.market.parser import (
    MarketParseError,
    MarketSnapshot,
    looks_like_market_file,
    normalise_symbol,
    parse_market_file,
    snapshot_from_mapping,
)
from edbgs.market.queries import load_market_lines, search_commodity
from edbgs.models.enums import MarketSource
from edbgs.models.galaxy import StarSystem, Station
from edbgs.models.market import Commodity, MarketItem, MarketState
from market_fixtures import (
    SAMPLE_ITEM_COUNT,
    SAMPLE_MARKET_ID,
    SAMPLE_STATION,
    SAMPLE_SYSTEM,
    as_carrier,
    eddn_commodities,
    hours_after,
    localised,
    market_bytes,
    market_payload,
    requires_market_fixture,
)

# `Platinum` in the supplied file: pure demand, no stock. The numbers are
# transcribed from the fixture rather than read back out of it, so a parser
# that silently rewrote a field would fail here instead of agreeing with
# itself.
PLATINUM_ID = 128049152
PLATINUM_SYMBOL = "$platinum_name;"
PLATINUM_SELL = 54622
PLATINUM_MEAN = 55505
PLATINUM_DEMAND = 25260

SAMPLE_SYSTEM_ADDRESS = 5079737705833


class TestSymbolNormalisation:
    """`D-31`: the journal and EDDN spell the same commodity differently."""

    @pytest.mark.parametrize(
        "raw",
        ["$platinum_name;", "platinum", "Platinum", "$Platinum_Name;", " platinum "],
    )
    def test_every_spelling_reduces_to_one_key(self, raw: str) -> None:
        assert normalise_symbol(raw) == "platinum"

    def test_distinct_commodities_stay_distinct(self) -> None:
        """The normalisation must not collapse two commodities into one."""
        assert normalise_symbol("$gold_name;") != normalise_symbol("$silver_name;")


class TestFileDiscrimination:
    """One upload form takes both kinds of file, so something has to choose."""

    @requires_market_fixture
    def test_a_market_file_is_recognised(self) -> None:
        assert looks_like_market_file("Market.json", market_bytes())

    @requires_market_fixture
    def test_a_renamed_market_file_is_still_recognised(self) -> None:
        """The name is a hint; the bytes are the evidence."""
        assert looks_like_market_file("zeppelin-beacon.json", market_bytes())

    def test_a_journal_is_not_a_market(self) -> None:
        line = b'{"timestamp":"2026-03-30T10:00:00Z","event":"Fileheader"}\n'
        assert not looks_like_market_file("Journal.2026-03-30T100000.01.log", line)

    def test_a_market_event_stub_is_not_a_market_file(self) -> None:
        """The journal's `Market` stub names the id and carries no prices.

        There are 2,203 of them in the corpus (04-DATA-MODEL.md), and
        mistaking one for a market file would store an empty market over a
        real one.
        """
        stub = b'{"timestamp":"2026-03-30T10:36:34Z","event":"Market","MarketID":4319465731}'
        assert not looks_like_market_file("stub.json", stub)


class TestParsing:
    """06-PLAN.md names the supplied file by id and item count."""

    @requires_market_fixture
    def test_the_supplied_file_parses_to_what_the_spec_describes(self) -> None:
        snapshot = parse_market_file(market_bytes())

        assert snapshot.market_id == SAMPLE_MARKET_ID
        assert snapshot.station_name == SAMPLE_STATION
        assert snapshot.system_name == SAMPLE_SYSTEM
        assert len(snapshot.items) == SAMPLE_ITEM_COUNT

    @requires_market_fixture
    def test_the_timestamp_is_timezone_aware_utc(self) -> None:
        """Domain rule 2. A naive datetime reaching the DB is a test failure."""
        snapshot = parse_market_file(market_bytes())

        offset = snapshot.captured_at.utcoffset()
        assert offset is not None
        assert offset.total_seconds() == 0

    @requires_market_fixture
    def test_a_coriolis_is_not_a_carrier(self) -> None:
        assert parse_market_file(market_bytes()).is_carrier is False

    @requires_market_fixture
    def test_a_carrier_is_decided_from_station_type(self) -> None:
        """`FR-MKT-03`, and 04-DATA-MODEL.md: the data shape is identical."""
        carrier = snapshot_from_mapping(as_carrier(market_payload()))
        coriolis = parse_market_file(market_bytes())

        assert carrier.is_carrier is True
        # The thing that makes the flag necessary: same commodities, both ways.
        assert len(carrier.items) == len(coriolis.items)

    def test_a_snapshot_with_no_station_type_says_it_does_not_know(self) -> None:
        """EDDN carries none, and `None` is not `False` (`FR-MKT-03`)."""
        snapshot = snapshot_from_mapping(
            {
                "timestamp": "2026-03-30T10:36:34Z",
                "MarketID": 1,
                "Items": [{"id": 1, "Name": "$gold_name;"}],
            }
        )
        assert snapshot.is_carrier is None

    def test_a_file_that_is_not_json_is_refused_readably(self) -> None:
        with pytest.raises(MarketParseError) as caught:
            parse_market_file(b"not json at all")
        assert "JSON" in str(caught.value)

    def test_a_market_with_no_items_is_refused(self) -> None:
        with pytest.raises(MarketParseError):
            snapshot_from_mapping(
                {"timestamp": "2026-03-30T10:36:34Z", "MarketID": 1, "Items": []}
            )


class TestLocalisation:
    """`FR-ING-17`, the commodity half.

    06-PLAN.md defers this assertion out of Phase 2 — "The commodity and
    mission form of the same assertion belongs to the phases that create
    those tables" — and `commodity` and `market_item` are created here.
    """

    @requires_market_fixture
    def test_a_non_english_client_produces_identical_keys_and_prices(self) -> None:
        english = snapshot_from_mapping(market_payload())
        french = snapshot_from_mapping(localised(market_payload()))

        def keyed(
            snapshot: MarketSnapshot,
        ) -> list[tuple[int, str, int, int, int, int]]:
            return sorted(
                (
                    item.commodity_id,
                    item.symbol,
                    item.buy_price,
                    item.sell_price,
                    item.stock,
                    item.demand,
                )
                for item in snapshot.items
            )

        assert keyed(english) == keyed(french)

    @requires_market_fixture
    def test_only_the_display_text_differs(self) -> None:
        """Proves the fixture is actually exercising the invariant.

        If the localised copy were identical in every field, the test above
        would pass without testing anything.
        """
        english = snapshot_from_mapping(market_payload())
        french = snapshot_from_mapping(localised(market_payload()))

        assert [item.name for item in english.items] != [
            item.name for item in french.items
        ]


async def _seed_system(session: AsyncSession) -> None:
    """The system the sample market sits in, so the station can be placed."""
    session.add(
        StarSystem(system_address=SAMPLE_SYSTEM_ADDRESS, name=SAMPLE_SYSTEM)
    )
    await session.flush()


@pytest.mark.db
@pytest.mark.asyncio
class TestSnapshotIngest:
    """"The supplied Market.json loads and renders with correct
    buy/sell/stock/demand." (06-PLAN.md Phase 7)
    """

    @requires_market_fixture
    async def test_the_sample_market_loads_with_its_values_intact(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        snapshot = parse_market_file(market_bytes())

        outcome = await apply_snapshot(
            ingest_db, snapshot, source=MarketSource.journal
        )
        await ingest_db.commit()

        assert outcome.stored
        assert outcome.item_count == SAMPLE_ITEM_COUNT

        state = await ingest_db.get(MarketState, SAMPLE_MARKET_ID)
        assert state is not None
        assert state.item_count == SAMPLE_ITEM_COUNT
        assert state.source == MarketSource.journal
        # No commander: a `Market.json` names none.
        assert state.cmdr_id is None

        stored = (
            await ingest_db.execute(
                select(func.count()).select_from(MarketItem).where(
                    MarketItem.market_id == SAMPLE_MARKET_ID
                )
            )
        ).scalar_one()
        assert stored == SAMPLE_ITEM_COUNT

        platinum = await ingest_db.get(MarketItem, (SAMPLE_MARKET_ID, PLATINUM_ID))
        assert platinum is not None
        assert platinum.sell_price == PLATINUM_SELL
        assert platinum.mean_price == PLATINUM_MEAN
        assert platinum.demand == PLATINUM_DEMAND
        assert platinum.buy_price == 0
        assert platinum.stock == 0
        assert platinum.is_consumer is True
        assert platinum.is_producer is False

    @requires_market_fixture
    async def test_the_commodity_reference_is_keyed_on_symbol_not_name(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db, parse_market_file(market_bytes()), source=MarketSource.journal
        )
        await ingest_db.commit()

        commodity = await ingest_db.get(Commodity, PLATINUM_ID)
        assert commodity is not None
        assert commodity.symbol == PLATINUM_SYMBOL

    @requires_market_fixture
    async def test_the_station_is_placed_in_its_system(
        self, ingest_db: AsyncSession
    ) -> None:
        """`Market.json` carries a system name and no `SystemAddress`."""
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db, parse_market_file(market_bytes()), source=MarketSource.journal
        )
        await ingest_db.commit()

        station = await ingest_db.get(Station, SAMPLE_MARKET_ID)
        assert station is not None
        assert station.system_address == SAMPLE_SYSTEM_ADDRESS
        assert station.is_carrier is False

    @requires_market_fixture
    async def test_a_market_for_an_unplaceable_system_is_still_stored(
        self, ingest_db: AsyncSession
    ) -> None:
        """An unresolvable name leaves `system_address` null rather than guessing."""
        snapshot = parse_market_file(market_bytes())

        outcome = await apply_snapshot(
            ingest_db, snapshot, source=MarketSource.journal
        )
        await ingest_db.commit()

        assert outcome.stored
        station = await ingest_db.get(Station, SAMPLE_MARKET_ID)
        assert station is not None
        assert station.system_address is None


@pytest.mark.db
@pytest.mark.asyncio
class TestLatestOnly:
    """"A newer snapshot replaces an older one; an older snapshot is rejected
    with a message." (06-PLAN.md Phase 7, `FR-MKT-02`)
    """

    @requires_market_fixture
    async def test_a_newer_snapshot_replaces_an_older_one(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        payload = market_payload()
        await apply_snapshot(
            ingest_db, snapshot_from_mapping(payload), source=MarketSource.journal
        )
        await ingest_db.commit()

        newer = snapshot_from_mapping(hours_after(payload, 6))
        outcome = await apply_snapshot(
            ingest_db, newer, source=MarketSource.journal
        )
        await ingest_db.commit()

        assert outcome.stored
        state = await ingest_db.get(MarketState, SAMPLE_MARKET_ID)
        assert state is not None
        assert state.captured_at == newer.captured_at

    @requires_market_fixture
    async def test_an_older_snapshot_is_rejected_with_a_message(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        payload = market_payload()
        newer = snapshot_from_mapping(hours_after(payload, 6))
        await apply_snapshot(ingest_db, newer, source=MarketSource.journal)
        await ingest_db.commit()

        outcome = await apply_snapshot(
            ingest_db, snapshot_from_mapping(payload), source=MarketSource.journal
        )
        await ingest_db.commit()

        assert not outcome.stored
        assert outcome.reason == MarketIngestResult.STALE
        assert outcome.message is not None
        assert SAMPLE_STATION in outcome.message

        state = await ingest_db.get(MarketState, SAMPLE_MARKET_ID)
        assert state is not None
        assert state.captured_at == newer.captured_at

    @requires_market_fixture
    async def test_re_uploading_the_same_file_changes_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        """Idempotence: the same snapshot twice is not newer than itself."""
        await _seed_system(ingest_db)
        snapshot = parse_market_file(market_bytes())
        await apply_snapshot(ingest_db, snapshot, source=MarketSource.journal)
        await ingest_db.commit()

        outcome = await apply_snapshot(
            ingest_db, snapshot, source=MarketSource.journal
        )
        await ingest_db.commit()

        assert not outcome.stored
        assert outcome.reason == MarketIngestResult.STALE

    @requires_market_fixture
    async def test_a_commodity_dropped_by_the_station_loses_its_row(
        self, ingest_db: AsyncSession
    ) -> None:
        """Replace, never merge (04-DATA-MODEL.md).

        A merge would leave a commodity the station no longer trades on the
        page forever, priced at whatever it cost the last time anyone looked.
        """
        await _seed_system(ingest_db)
        payload = market_payload()
        await apply_snapshot(
            ingest_db, snapshot_from_mapping(payload), source=MarketSource.journal
        )
        await ingest_db.commit()

        thinner = hours_after(payload, 6)
        thinner["Items"] = [
            item for item in thinner["Items"] if item["id"] != PLATINUM_ID
        ]
        await apply_snapshot(
            ingest_db, snapshot_from_mapping(thinner), source=MarketSource.journal
        )
        await ingest_db.commit()

        assert await ingest_db.get(MarketItem, (SAMPLE_MARKET_ID, PLATINUM_ID)) is None
        lines = await load_market_lines(ingest_db, SAMPLE_MARKET_ID)
        assert len(lines) == SAMPLE_ITEM_COUNT - 1


@pytest.mark.db
@pytest.mark.asyncio
class TestCarriers:
    """"Carrier markets are stored, flagged, and absent from default views."
    (06-PLAN.md Phase 7, `FR-MKT-03`)
    """

    @requires_market_fixture
    async def test_a_carrier_market_is_stored_and_flagged(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        carrier = snapshot_from_mapping(as_carrier(market_payload()))

        outcome = await apply_snapshot(
            ingest_db, carrier, source=MarketSource.journal
        )
        await ingest_db.commit()

        assert outcome.stored
        station = await ingest_db.get(Station, carrier.market_id)
        assert station is not None
        assert station.is_carrier is True

    @requires_market_fixture
    async def test_a_carrier_is_absent_from_a_default_search(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db,
            snapshot_from_mapping(as_carrier(market_payload())),
            source=MarketSource.journal,
        )
        await ingest_db.commit()

        default = await search_commodity(
            ingest_db,
            commodity_id=PLATINUM_ID,
            mode="sell",
            visible_systems={SAMPLE_SYSTEM_ADDRESS},
        )
        included = await search_commodity(
            ingest_db,
            commodity_id=PLATINUM_ID,
            mode="sell",
            visible_systems={SAMPLE_SYSTEM_ADDRESS},
            include_carriers=True,
        )

        assert default == []
        assert [hit.is_carrier for hit in included] == [True]


@pytest.mark.db
@pytest.mark.asyncio
class TestCommoditySearch:
    """"Commodity search returns sellers and buyers across monitored systems
    with age shown." (06-PLAN.md Phase 7, `FR-MKT-05`)
    """

    @requires_market_fixture
    async def test_selling_finds_a_station_with_demand(
        self, ingest_db: AsyncSession
    ) -> None:
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db, parse_market_file(market_bytes()), source=MarketSource.journal
        )
        await ingest_db.commit()

        hits = await search_commodity(
            ingest_db,
            commodity_id=PLATINUM_ID,
            mode="sell",
            visible_systems={SAMPLE_SYSTEM_ADDRESS},
        )

        assert len(hits) == 1
        assert hits[0].market_id == SAMPLE_MARKET_ID
        # The price a seller cares about is what the station pays.
        assert hits[0].price == PLATINUM_SELL
        assert hits[0].demand == PLATINUM_DEMAND
        assert hits[0].system_name == SAMPLE_SYSTEM
        assert hits[0].age_seconds > 0

    @requires_market_fixture
    async def test_buying_does_not_find_a_station_with_no_stock(
        self, ingest_db: AsyncSession
    ) -> None:
        """Platinum at this station is pure demand. Nobody can buy it here."""
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db, parse_market_file(market_bytes()), source=MarketSource.journal
        )
        await ingest_db.commit()

        hits = await search_commodity(
            ingest_db,
            commodity_id=PLATINUM_ID,
            mode="buy",
            visible_systems={SAMPLE_SYSTEM_ADDRESS},
        )

        assert hits == []

    @requires_market_fixture
    async def test_a_system_the_squadron_does_not_watch_is_invisible(
        self, ingest_db: AsyncSession
    ) -> None:
        """CLAUDE.md domain rule 7: tenancy is enforced in the query layer."""
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db, parse_market_file(market_bytes()), source=MarketSource.journal
        )
        await ingest_db.commit()

        hits = await search_commodity(
            ingest_db,
            commodity_id=PLATINUM_ID,
            mode="sell",
            visible_systems={999999},
        )

        assert hits == []

    @requires_market_fixture
    async def test_an_empty_visible_set_returns_nothing(
        self, ingest_db: AsyncSession
    ) -> None:
        """A squadron monitoring nothing must not fall through to everything."""
        await _seed_system(ingest_db)
        await apply_snapshot(
            ingest_db, parse_market_file(market_bytes()), source=MarketSource.journal
        )
        await ingest_db.commit()

        hits = await search_commodity(
            ingest_db,
            commodity_id=PLATINUM_ID,
            mode="sell",
            visible_systems=set(),
        )

        assert hits == []


@pytest.mark.db
@pytest.mark.asyncio
class TestEddnMarkets:
    """`D-31`: EDDN prices a commodity without naming or identifying it."""

    @requires_market_fixture
    async def test_an_unseen_commodity_cannot_be_resolved(
        self, ingest_db: AsyncSession
    ) -> None:
        index = CommodityIndex()
        await index.refresh(ingest_db)

        snapshot, unknown = snapshot_from_commodity_message(
            {
                "timestamp": "2026-03-30T12:00:00Z",
                "marketId": SAMPLE_MARKET_ID,
                "stationName": SAMPLE_STATION,
                "systemName": SAMPLE_SYSTEM,
                "commodities": eddn_commodities(market_payload()),
            },
            index=index,
        )

        assert snapshot is None
        assert unknown == 5

    @requires_market_fixture
    async def test_a_market_file_teaches_the_index_and_eddn_then_lands(
        self, ingest_db: AsyncSession
    ) -> None:
        """One `Market.json` introduces the commodity list EDDN needs."""
        await _seed_system(ingest_db)
        payload = market_payload()
        await apply_snapshot(
            ingest_db, snapshot_from_mapping(payload), source=MarketSource.journal
        )
        await ingest_db.commit()

        index = CommodityIndex()
        await index.refresh(ingest_db)
        assert len(index) == SAMPLE_ITEM_COUNT

        snapshot, unknown = snapshot_from_commodity_message(
            {
                "timestamp": hours_after(payload, 6)["timestamp"],
                "marketId": SAMPLE_MARKET_ID,
                "stationName": SAMPLE_STATION,
                "systemName": SAMPLE_SYSTEM,
                "commodities": eddn_commodities(payload),
            },
            index=index,
        )
        assert snapshot is not None
        assert unknown == 0

        outcome = await apply_snapshot(
            ingest_db,
            snapshot,
            source=MarketSource.eddn,
            monitored={SAMPLE_SYSTEM_ADDRESS},
        )
        await ingest_db.commit()

        assert outcome.stored
        state = await ingest_db.get(MarketState, SAMPLE_MARKET_ID)
        assert state is not None
        assert state.source == MarketSource.eddn
        assert state.cmdr_id is None

    @requires_market_fixture
    async def test_eddn_never_overwrites_a_commodity_name_with_a_null(
        self, ingest_db: AsyncSession
    ) -> None:
        """An EDDN line prices a commodity; it does not describe one."""
        await _seed_system(ingest_db)
        payload = market_payload()
        await apply_snapshot(
            ingest_db, snapshot_from_mapping(payload), source=MarketSource.journal
        )
        await ingest_db.commit()

        index = CommodityIndex()
        await index.refresh(ingest_db)
        snapshot, _ = snapshot_from_commodity_message(
            {
                "timestamp": hours_after(payload, 6)["timestamp"],
                "marketId": SAMPLE_MARKET_ID,
                "stationName": SAMPLE_STATION,
                "systemName": SAMPLE_SYSTEM,
                "commodities": eddn_commodities(payload),
            },
            index=index,
        )
        assert snapshot is not None
        await apply_snapshot(
            ingest_db,
            snapshot,
            source=MarketSource.eddn,
            monitored={SAMPLE_SYSTEM_ADDRESS},
        )
        await ingest_db.commit()

        commodity = await ingest_db.get(Commodity, PLATINUM_ID)
        assert commodity is not None
        assert commodity.name == "Platinum"

    async def test_an_unknown_station_is_refused_rather_than_guessed(
        self, ingest_db: AsyncSession
    ) -> None:
        """`FR-MKT-03`: a market that might be a carrier's is not stored.

        EDDN carries no `StationType`, so a station we have never docked at
        has no knowable carrier flag — and a wrong `false` would put a
        carrier in front of every pilot.
        """
        snapshot = snapshot_from_mapping(
            {
                "timestamp": "2026-03-30T10:36:34Z",
                "MarketID": 424242,
                "StarSystem": SAMPLE_SYSTEM,
                "Items": [{"id": PLATINUM_ID, "Name": PLATINUM_SYMBOL}],
            }
        )

        outcome = await apply_snapshot(
            ingest_db, snapshot, source=MarketSource.eddn
        )

        assert not outcome.stored
        assert outcome.reason == MarketIngestResult.UNKNOWN_STATION

    async def test_an_unmonitored_system_is_not_written(
        self, ingest_db: AsyncSession
    ) -> None:
        """`D-09`: the relay offers the galaxy; we store what we watch."""
        await _seed_system(ingest_db)
        snapshot = snapshot_from_mapping(
            {
                "timestamp": "2026-03-30T10:36:34Z",
                "MarketID": 424242,
                "StationName": "Somewhere Else",
                "StationType": "Coriolis",
                "StarSystem": SAMPLE_SYSTEM,
                "Items": [{"id": PLATINUM_ID, "Name": PLATINUM_SYMBOL}],
            }
        )

        outcome = await apply_snapshot(
            ingest_db, snapshot, source=MarketSource.eddn, monitored=set()
        )

        assert not outcome.stored
        assert outcome.reason == MarketIngestResult.NOT_MONITORED
