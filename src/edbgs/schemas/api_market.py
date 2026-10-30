"""Published shapes for the market half of `/api/v1`.

Implements FR-API-01 over two rows of 05-API.md's read table:
`GET /stations/{market_id}` and `GET /market/search`.

Two things the field documentation has to carry, because both have a
plausible wrong reading and both would send a pilot to the wrong station:

- **Which price is which.** `sell_price` is what the station *pays you*;
  `buy_price` is what it *charges you*. `mode` is named for what the pilot
  does, so `mode=sell` ranks by a high `sell_price` and needs demand
  (`edbgs.market.queries` states this once for the whole codebase).
- **Producer and consumer flags may be absent.** A `Market.json` carries
  them; an EDDN `commodity/3` message does not, so `flags_known` is false
  for an EDDN snapshot and the two booleans are then meaningless rather
  than false (`D-31`). Rendering an absence as a fact is the failure this
  field exists to prevent.

`FR-MKT-06`: nothing in this module is ever sent anywhere. These are
response shapes for the squadron's own clients.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from edbgs.market.queries import MarketLine, SearchHit
from edbgs.models.galaxy import Station
from edbgs.models.market import MarketState
from edbgs.schemas.api import age_of

PRICE_NOTE = "Credits per tonne, as the snapshot recorded it — not a live quote."


class MarketLineOut(BaseModel):
    """One commodity row of one station's market."""

    model_config = ConfigDict(frozen=True)

    commodity_id: int = Field(
        description="The game's own commodity id. The key; names are display only."
    )
    symbol: str = Field(description="Normalised game symbol, e.g. `platinum`.")
    name: str | None = Field(default=None, description="Localised display name.")
    category: str | None
    is_rare: bool
    buy_price: int = Field(description=f"What the station charges you. {PRICE_NOTE}")
    sell_price: int = Field(description=f"What the station pays you. {PRICE_NOTE}")
    mean_price: int
    stock: int = Field(description="Units available to buy.")
    demand: int = Field(description="Units the station wants.")
    stock_bracket: int | None
    demand_bracket: int | None
    is_producer: bool = Field(
        description="Meaningless unless the station's `flags_known` is true (`D-31`)."
    )
    is_consumer: bool = Field(
        description="Meaningless unless the station's `flags_known` is true (`D-31`)."
    )

    @classmethod
    def from_line(cls, line: MarketLine) -> MarketLineOut:
        return cls(
            commodity_id=line.commodity_id,
            symbol=line.symbol,
            name=line.name,
            category=line.category,
            is_rare=line.is_rare,
            buy_price=line.buy_price,
            sell_price=line.sell_price,
            mean_price=line.mean_price,
            stock=line.stock,
            demand=line.demand,
            stock_bracket=line.stock_bracket,
            demand_bracket=line.demand_bracket,
            is_producer=line.is_producer,
            is_consumer=line.is_consumer,
        )


class StationMarketOut(BaseModel):
    """`GET /stations/{market_id}`: the station and its full commodity table.

    Staleness is per station, not per row: a market is captured whole, so
    every line in it is exactly as old as the snapshot (`FR-MKT-04`).
    """

    model_config = ConfigDict(frozen=True)

    market_id: int
    name: str
    station_type: str | None
    is_carrier: bool
    system_address: int | None = Field(
        default=None,
        description=(
            "Null when the market could not be placed: `Market.json` carries "
            "a system *name* and no address, so a market for a system we "
            "have never seen has nowhere to go (`D-31`)."
        ),
    )
    distance_ls: float | None
    pad_large: int | None
    has_market: bool
    item_count: int
    flags_known: bool = Field(
        description=(
            "True when the snapshot came from a `Market.json`, which carries "
            "producer/consumer flags. False for an EDDN snapshot, whose "
            "`is_producer`/`is_consumer` values must be ignored (`D-31`)."
        )
    )
    observed_at: datetime | None = Field(
        default=None, description="When the game wrote the snapshot."
    )
    source: str | None = Field(default=None, description="journal or eddn.")
    age_seconds: float | None = None
    commodities: list[MarketLineOut]

    @classmethod
    def build(
        cls,
        station: Station,
        state: MarketState | None,
        lines: list[MarketLine],
    ) -> StationMarketOut:
        return cls(
            market_id=station.market_id,
            name=station.name,
            station_type=station.station_type,
            is_carrier=station.is_carrier,
            system_address=station.system_address,
            distance_ls=station.distance_ls,
            pad_large=station.pad_large,
            has_market=state is not None,
            item_count=state.item_count if state else 0,
            flags_known=state is not None and state.source.value == "journal",
            observed_at=state.captured_at if state else None,
            source=state.source.value if state else None,
            age_seconds=age_of(state.captured_at if state else None),
            commodities=[MarketLineOut.from_line(line) for line in lines],
        )


class MarketSearchHitOut(BaseModel):
    """One station answering a commodity search (`FR-MKT-05`, `UC-10`)."""

    model_config = ConfigDict(frozen=True)

    market_id: int
    station_name: str
    station_type: str | None
    is_carrier: bool
    system_address: int | None
    system_name: str | None
    distance_ls: float | None
    pad_large: int | None
    price: int = Field(
        description=(
            "What the pilot gets or pays, for the requested `mode`: the "
            "station's `sell_price` for `mode=sell`, its `buy_price` for "
            f"`mode=buy`. {PRICE_NOTE}"
        )
    )
    stock: int
    demand: int
    observed_at: datetime
    age_seconds: float

    @classmethod
    def from_hit(cls, hit: SearchHit) -> MarketSearchHitOut:
        return cls(
            market_id=hit.market_id,
            station_name=hit.station_name,
            station_type=hit.station_type,
            is_carrier=hit.is_carrier,
            system_address=hit.system_address,
            system_name=hit.system_name,
            distance_ls=hit.distance_ls,
            pad_large=hit.pad_large,
            price=hit.price,
            stock=hit.stock,
            demand=hit.demand,
            observed_at=hit.captured_at,
            age_seconds=hit.age_seconds,
        )


__all__ = [
    "MarketLineOut",
    "MarketSearchHitOut",
    "StationMarketOut",
]
