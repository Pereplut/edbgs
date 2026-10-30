"""Reading markets: one station's table, and the commodity search.

Implements the query half of `FR-MKT-04` (station page with per-station
staleness) and `FR-MKT-05` (who buys, who sells, across monitored systems).

**Tenancy is enforced here, not in a template** (CLAUDE.md domain rule 7).
Every search takes the set of system addresses the caller may see, resolved
from their squadron by the route, and the filter is a SQL predicate. A
template that filtered by squadron would be a security bug; so would a query
that returned everything and trusted the page not to render it.

**Carriers are excluded unless asked for** (`FR-MKT-03`). The default on
every entry point here is `include_carriers=False`, so forgetting the
argument fails safe: a carrier that jumped away last week is not an answer
to "where can I sell this".

### Which price is which

This is the one thing in the module that is easy to get backwards, so it is
stated once and referred to everywhere else:

- `market_item.sell_price` is what the station **pays you**. A pilot with a
  hold full of platinum wants a high one — that is `mode="sell"`, and it
  needs `demand > 0`.
- `market_item.buy_price` is what the station **charges you**. A pilot
  filling a hold wants a low one — that is `mode="buy"`, and it needs
  `stock > 0`.

The mode is named for what the *pilot* does, which is how `FR-MKT-05` and
05-API.md's `?mode=buy|sell` read it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.market.parser import normalise_symbol
from edbgs.models.galaxy import StarSystem, Station
from edbgs.models.market import Commodity, MarketItem, MarketState

SearchMode = Literal["buy", "sell"]
PadSize = Literal["any", "small", "medium", "large"]

SEARCH_LIMIT = 100
"""Rows returned by one commodity search.

05-API.md caps a list at 200; a trade search is read by eye rather than
paged through, and a hundred stations is already more than anyone will fly
to.
"""


@dataclass(frozen=True, slots=True)
class MarketLine:
    """One commodity row of one station's market table."""

    commodity_id: int
    symbol: str
    name: str | None
    category: str | None
    is_rare: bool
    buy_price: int
    sell_price: int
    mean_price: int
    stock: int
    demand: int
    stock_bracket: int | None
    demand_bracket: int | None
    is_producer: bool
    is_consumer: bool

    @property
    def display_name(self) -> str:
        """Localised name when we have one, symbol when we do not.

        Display only. Nothing matches on this (`D-14`, domain rule 11).
        """
        return self.name or self.symbol


@dataclass(frozen=True, slots=True)
class SearchHit:
    """One station answering a commodity search (`FR-MKT-05`)."""

    market_id: int
    station_name: str
    station_type: str | None
    is_carrier: bool
    system_address: int | None
    system_name: str | None
    distance_ls: float | None
    pad_large: int | None
    price: int
    stock: int
    demand: int
    captured_at: datetime

    @property
    def age_seconds(self) -> float:
        return (datetime.now(UTC) - self.captured_at).total_seconds()


async def load_station(session: AsyncSession, market_id: int) -> Station | None:
    return await session.get(Station, market_id)


async def load_market_state(session: AsyncSession, market_id: int) -> MarketState | None:
    return await session.get(MarketState, market_id)


async def load_market_lines(session: AsyncSession, market_id: int) -> list[MarketLine]:
    """Every commodity line of one station, joined to its commodity row.

    Ordered by category then display name so the page reads like the
    in-game market rather than like a primary key.
    """
    statement = (
        select(MarketItem, Commodity)
        .join(Commodity, Commodity.id == MarketItem.commodity_id)
        .where(MarketItem.market_id == market_id)
        .order_by(Commodity.category, Commodity.name, Commodity.symbol)
    )
    rows = (await session.execute(statement)).all()
    return [
        MarketLine(
            commodity_id=commodity.id,
            symbol=commodity.symbol,
            name=commodity.name,
            category=commodity.category,
            is_rare=commodity.is_rare,
            buy_price=item.buy_price,
            sell_price=item.sell_price,
            mean_price=item.mean_price,
            stock=item.stock,
            demand=item.demand,
            stock_bracket=item.stock_bracket,
            demand_bracket=item.demand_bracket,
            is_producer=item.is_producer,
            is_consumer=item.is_consumer,
        )
        for item, commodity in rows
    ]


async def load_commodity(session: AsyncSession, commodity_id: int) -> Commodity | None:
    return await session.get(Commodity, commodity_id)


async def find_commodities(
    session: AsyncSession, term: str, *, limit: int = 25
) -> list[Commodity]:
    """Commodities matching a search term.

    Matches the **symbol** exactly after normalisation, and the display
    name or category by substring. The symbol match is the reliable one;
    the name and category matches are a convenience for a pilot typing what
    the game showed them, and they are filters on the result set rather
    than keys (domain rule 11) — which is why a term matching more than one
    commodity renders the choice instead of picking one.
    """
    cleaned = term.strip()
    if not cleaned:
        return []
    pattern = f"%{cleaned}%"
    statement = (
        select(Commodity)
        .where(
            or_(
                Commodity.symbol == cleaned,
                func.lower(Commodity.symbol) == normalise_symbol(cleaned),
                Commodity.name.ilike(pattern),
                Commodity.category.ilike(pattern),
            )
        )
        .order_by(Commodity.name, Commodity.symbol)
        .limit(limit)
    )
    return list((await session.execute(statement)).scalars().all())


def _visible_market_query(
    *, visible_systems: set[int], include_carriers: bool
) -> Select[tuple[MarketItem, Station, MarketState, StarSystem]]:
    """The join every search shares, with tenancy and carriers already applied."""
    statement = (
        select(MarketItem, Station, MarketState, StarSystem)
        .join(MarketState, MarketState.market_id == MarketItem.market_id)
        .join(Station, Station.market_id == MarketItem.market_id)
        .join(StarSystem, StarSystem.system_address == Station.system_address)
        # CLAUDE.md domain rule 7: the tenancy filter is a predicate here,
        # never a condition in a template. A market in a system this
        # squadron does not watch is not returned at all.
        .where(Station.system_address.in_(visible_systems))
    )
    if not include_carriers:
        statement = statement.where(Station.is_carrier.is_(False))
    return statement


async def search_commodity(
    session: AsyncSession,
    *,
    commodity_id: int,
    mode: SearchMode,
    visible_systems: set[int],
    include_carriers: bool = False,
    min_pad: PadSize = "any",
    max_age_hours: int | None = None,
    limit: int = SEARCH_LIMIT,
) -> list[SearchHit]:
    """Stations that buy or sell one commodity (`FR-MKT-05`).

    `mode` is named for the pilot: `"sell"` finds somewhere to sell *to*
    (high `sell_price`, `demand > 0`), `"buy"` finds somewhere to buy *from*
    (low `buy_price`, `stock > 0`). See the module docstring.
    """
    if not visible_systems:
        return []

    statement = _visible_market_query(
        visible_systems=visible_systems, include_carriers=include_carriers
    ).where(MarketItem.commodity_id == commodity_id)

    if mode == "sell":
        statement = statement.where(MarketItem.demand > 0).order_by(
            MarketItem.sell_price.desc()
        )
    else:
        statement = statement.where(MarketItem.stock > 0).order_by(
            MarketItem.buy_price.asc()
        )

    if min_pad == "large":
        statement = statement.where(Station.pad_large > 0)
    elif min_pad == "medium":
        statement = statement.where(
            or_(Station.pad_large > 0, Station.pad_medium > 0)
        )

    if max_age_hours is not None:
        cutoff = datetime.now(UTC) - timedelta(hours=max_age_hours)
        statement = statement.where(MarketState.captured_at >= cutoff)

    rows = (await session.execute(statement.limit(limit))).all()
    return [
        SearchHit(
            market_id=station.market_id,
            station_name=station.name,
            station_type=station.station_type,
            is_carrier=station.is_carrier,
            system_address=station.system_address,
            system_name=system.name,
            distance_ls=station.distance_ls,
            pad_large=station.pad_large,
            price=item.sell_price if mode == "sell" else item.buy_price,
            stock=item.stock,
            demand=item.demand,
            captured_at=state.captured_at,
        )
        for item, station, state, system in rows
    ]


async def monitored_market_ids(
    session: AsyncSession, monitored: set[int]
) -> set[int]:
    """`MarketID`s of every station in a monitored system.

    The EDDN subscriber holds this in memory and refreshes it on a timer,
    for the same reason it holds the monitored system set that way: the
    filter is the hot path, and the relay carries millions of messages a day
    (03-ARCHITECTURE.md Stage 5, `NFR-PERF-03`). A `commodity/3` message
    carries no `SystemAddress`, so `marketId` is the only key available to
    test — and testing it against a set in memory is what keeps the
    subscriber from opening a database session for every market in the
    galaxy.

    Bounded by the stations in the squadrons' monitored systems, not by
    traffic, so it does not grow as the subscriber runs.
    """
    if not monitored:
        return set()
    statement = select(Station.market_id).where(Station.system_address.in_(monitored))
    return set((await session.execute(statement)).scalars().all())


async def markets_in_system(
    session: AsyncSession, system_address: int, *, include_carriers: bool = False
) -> dict[int, MarketState]:
    """Market states for every station in one system, keyed by `MarketID`.

    Lets the system page mark which stations have a market worth opening
    without a query per row.
    """
    statement = (
        select(MarketState)
        .join(Station, Station.market_id == MarketState.market_id)
        .where(Station.system_address == system_address)
    )
    if not include_carriers:
        statement = statement.where(Station.is_carrier.is_(False))
    return {
        state.market_id: state
        for state in (await session.execute(statement)).scalars().all()
    }
