"""Applying one market snapshot to the database.

Implements FR-MKT-01/02/03. This is the only module that writes `commodity`,
`market_state` or `market_item`, whichever entry point the snapshot arrived
through — a `Market.json` upload, the EDMC plugin (Phase 8) or an EDDN
`commodity/3` message — which is `D-07` applied to markets.

Four rules are enforced here rather than by the callers, because every
caller would otherwise have to remember them:

1. **Latest only** (`FR-MKT-02`). A snapshot older than the stored
   `captured_at` is rejected and says so. `captured_at` is the moment the
   *game* wrote the file, never the moment it reached us, so uploading
   yesterday's file today cannot displace this morning's market.
2. **Replace, never merge.** The item rows for a station are deleted and
   reinserted in one transaction (04-DATA-MODEL.md). Merging would leave a
   commodity the station has stopped trading on the page forever.
3. **Carrier status is known or the snapshot is refused** (`FR-MKT-03`).
   Carriers are excluded from default views, so storing a market that might
   be a carrier's without knowing would put one in front of every pilot.
4. **Commodities are keyed by game id and symbol** (`D-14`, domain rule 11).
   The localised name is stored for display and never matched on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.market.parser import MarketSnapshot
from edbgs.models.enums import MarketSource, ObservationSource
from edbgs.models.galaxy import StarSystem, Station
from edbgs.models.market import Commodity, MarketItem, MarketState

logger = logging.getLogger(__name__)

_SOURCE_TO_OBSERVATION: Final[dict[MarketSource, ObservationSource]] = {
    MarketSource.journal: ObservationSource.journal,
    MarketSource.eddn: ObservationSource.eddn,
}


@dataclass(frozen=True, slots=True)
class MarketIngestResult:
    """What happened to one snapshot, in a form both callers can render.

    The upload page shows `message` to the pilot who sent the file; the EDDN
    subscriber counts `reason` and shows nobody anything, because the relay
    carries millions of messages a day and logging each one is its own
    outage.
    """

    market_id: int
    stored: bool
    reason: str
    message: str | None = None
    item_count: int = 0
    unknown_commodities: int = 0

    # Reasons, as counter keys. Bare assignments rather than annotated
    # ones: an annotation here would make each a dataclass *field* with a
    # default, which is not what a shared constant is.
    STORED = "stored"
    STALE = "stale"
    UNKNOWN_STATION = "unknown_station"
    NOT_MONITORED = "not_monitored"
    NO_KNOWN_COMMODITIES = "no_known_commodities"


async def _resolve_system_address(
    session: AsyncSession, snapshot: MarketSnapshot
) -> int | None:
    """Place a market in a system when the file does not carry the key.

    `Market.json` names `StarSystem` and carries no `SystemAddress`, so there
    is no key to place it by. The precedent is 04-DATA-MODEL.md's handling of
    conflict stakes, which resolves a station *name* against `station` and
    leaves it null when it cannot be placed: a name lookup with a null
    fallback is allowed where the game supplies nothing better, while keying
    on the name is not (domain rule 1).

    An ambiguous name resolves to nothing rather than to a guess. The market
    is still stored and still renders on its station page; it is only absent
    from searches that scope by system, which is the honest outcome for a
    market whose system we cannot name with certainty.
    """
    if not snapshot.system_name:
        return None
    matches = (
        (
            await session.execute(
                select(StarSystem.system_address)
                .where(func.lower(StarSystem.name) == snapshot.system_name.strip().lower())
                .limit(2)
            )
        )
        .scalars()
        .all()
    )
    if len(matches) == 1:
        return matches[0]
    return None


async def _ensure_station(
    session: AsyncSession, snapshot: MarketSnapshot, *, source: MarketSource
) -> Station | None:
    """Find the station, creating it only when the snapshot can describe it.

    An existing row is left completely alone. A `Market.json` knows four
    things about a station and a journal `Docked` knows fifteen — services,
    pads, distance, controlling faction — so letting a market snapshot update
    the row would trade a rich record for a poor one every time somebody
    opened a commodity market.
    """
    station = await session.get(Station, snapshot.market_id)
    if station is not None:
        return station

    is_carrier = snapshot.is_carrier
    if is_carrier is None:
        # Nothing to create the row from: without a `StationType` the
        # carrier flag would be a guess, and `FR-MKT-03` depends on it.
        return None

    system_address = await _resolve_system_address(session, snapshot)
    statement = (
        pg_insert(Station)
        .values(
            market_id=snapshot.market_id,
            system_address=system_address,
            name=snapshot.station_name or str(snapshot.market_id),
            station_type=snapshot.station_type,
            is_carrier=is_carrier,
            updated_at=snapshot.captured_at,
            updated_source=_SOURCE_TO_OBSERVATION[source],
        )
        .on_conflict_do_nothing(index_elements=["market_id"])
    )
    await session.execute(statement)
    return await session.get(Station, snapshot.market_id)


async def _upsert_commodities(session: AsyncSession, snapshot: MarketSnapshot) -> None:
    """Insert or refresh the commodity reference rows this snapshot names.

    Keyed on the game's numeric id. The localised name and category are
    refreshed because the most recently seen spelling is the best display
    text we have — and because they are display text, refreshing them cannot
    move a single row of market data (`D-14`).

    Only lines that actually describe a commodity are written. An EDDN
    `commodity/3` line prices a commodity without naming it, and refreshing
    from one would replace a stored name with a null (`D-31`).
    """
    rows = [
        {
            "id": item.commodity_id,
            "symbol": item.symbol,
            "name": item.name,
            "category_symbol": item.category_symbol,
            "category": item.category,
            "is_rare": item.is_rare,
        }
        for item in snapshot.items
        if item.carries_reference
    ]
    if not rows:
        return
    statement = pg_insert(Commodity).values(rows)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "symbol": statement.excluded.symbol,
                "name": statement.excluded.name,
                "category_symbol": statement.excluded.category_symbol,
                "category": statement.excluded.category,
                "is_rare": statement.excluded.is_rare,
            },
        )
    )


async def apply_snapshot(
    session: AsyncSession,
    snapshot: MarketSnapshot,
    *,
    source: MarketSource,
    cmdr_id: int | None = None,
    monitored: set[int] | None = None,
) -> MarketIngestResult:
    """Store one station's market, or explain why it was not stored.

    `monitored` restricts the write to systems a squadron watches (`D-09`,
    03-ARCHITECTURE.md Stage 5). It is passed for EDDN, where the relay
    offers the whole galaxy, and left `None` for an upload: a pilot who
    docked somewhere and sent us the file has already decided the market is
    interesting, and refusing it would reject a first-party file for a
    system the squadron may be about to monitor.
    """
    station = await _ensure_station(session, snapshot, source=source)
    if station is None:
        return MarketIngestResult(
            market_id=snapshot.market_id,
            stored=False,
            reason=MarketIngestResult.UNKNOWN_STATION,
            message=(
                "This market is for a station we have never seen, and the "
                "snapshot does not say whether it is a fleet carrier. Upload "
                "a journal covering the dock first."
            ),
        )

    if monitored is not None and (
        station.system_address is None or station.system_address not in monitored
    ):
        return MarketIngestResult(
            market_id=snapshot.market_id,
            stored=False,
            reason=MarketIngestResult.NOT_MONITORED,
        )

    existing = await session.get(MarketState, snapshot.market_id)
    if existing is not None and existing.captured_at >= snapshot.captured_at:
        stored_at = existing.captured_at.strftime("%Y-%m-%d %H:%M UTC")
        return MarketIngestResult(
            market_id=snapshot.market_id,
            stored=False,
            reason=MarketIngestResult.STALE,
            message=(
                f"A newer snapshot of {station.name} is already stored "
                f"({stored_at}). Only the latest market is kept."
            ),
        )

    await _upsert_commodities(session, snapshot)

    state = pg_insert(MarketState).values(
        market_id=snapshot.market_id,
        captured_at=snapshot.captured_at,
        source=source,
        cmdr_id=cmdr_id,
        item_count=len(snapshot.items),
        updated_at=datetime.now(UTC),
    )
    await session.execute(
        state.on_conflict_do_update(
            index_elements=["market_id"],
            set_={
                "captured_at": state.excluded.captured_at,
                "source": state.excluded.source,
                "cmdr_id": state.excluded.cmdr_id,
                "item_count": state.excluded.item_count,
                "updated_at": state.excluded.updated_at,
            },
        )
    )

    # Replace rather than merge: a commodity the station has stopped trading
    # must lose its row (04-DATA-MODEL.md). Both statements run inside the
    # caller's transaction, so a reader never sees the empty moment between.
    await session.execute(
        delete(MarketItem).where(MarketItem.market_id == snapshot.market_id)
    )
    await session.execute(
        insert(MarketItem),
        [
            {
                "market_id": snapshot.market_id,
                "commodity_id": item.commodity_id,
                "buy_price": item.buy_price,
                "sell_price": item.sell_price,
                "mean_price": item.mean_price,
                "stock": item.stock,
                "demand": item.demand,
                "stock_bracket": item.stock_bracket,
                "demand_bracket": item.demand_bracket,
                "is_producer": item.is_producer,
                "is_consumer": item.is_consumer,
            }
            for item in snapshot.items
        ],
    )

    logger.info(
        "market.stored",
        extra={
            "market_id": snapshot.market_id,
            "source": source.value,
            "items": len(snapshot.items),
        },
    )
    return MarketIngestResult(
        market_id=snapshot.market_id,
        stored=True,
        reason=MarketIngestResult.STORED,
        message=f"{station.name}: {len(snapshot.items)} commodities stored.",
        item_count=len(snapshot.items),
    )
