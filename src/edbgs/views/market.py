"""View models for the station page and the commodity search.

Implements the rendering half of `FR-MKT-03`, `FR-MKT-04` and `FR-MKT-05`.

Two decisions live here rather than in a template, for the same reason as
every other view model in this package: a template is the wrong place to
decide either, and CLAUDE.md forbids passing an ORM row to one.

- **Age and source travel with the market** (`FR-UI-05`). A market is a
  snapshot, and a two-day-old price is a different claim from a two-minute-old
  one. `age_label` and `is_stale` are computed once, from the moment the game
  wrote the file.
- **Producer and consumer flags are shown only when they were read**
  (`D-31`). A `Market.json` carries them; an EDDN `commodity/3` message does
  not. Rendering `false` for a snapshot that never said would present an
  absence as a fact, so `flags_known` gates the column instead.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel

from edbgs.market.queries import MarketLine, SearchHit
from edbgs.models.enums import MarketSource
from edbgs.models.galaxy import Station
from edbgs.models.market import MarketState
from edbgs.views.base import STALE_AFTER_SECONDS, age_label


class MarketLineView(BaseModel):
    """One commodity row of a station's market table (`FR-MKT-04`)."""

    commodity_id: int
    symbol: str
    display_name: str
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

    @classmethod
    def from_line(cls, line: MarketLine) -> MarketLineView:
        return cls(
            commodity_id=line.commodity_id,
            symbol=line.symbol,
            display_name=line.display_name,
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

    @property
    def sells(self) -> bool:
        """The station has this in stock, so a pilot can buy it."""
        return self.stock > 0

    @property
    def buys(self) -> bool:
        """The station wants this, so a pilot can sell it."""
        return self.demand > 0

    @property
    def price_against_mean(self) -> int | None:
        """How far the station's payout sits from the galactic mean.

        Positive is a better-than-average sale. `None` when the game did not
        give a mean, which happens for rare goods at their origin.
        """
        if not self.mean_price or not self.buys:
            return None
        return self.sell_price - self.mean_price


class StationMarketView(BaseModel):
    """The station page header: what this station is, and how fresh its market is."""

    market_id: int
    name: str
    station_type: str | None
    is_carrier: bool
    system_address: int | None
    distance_ls: float | None
    pad_large: int | None
    pad_medium: int | None
    pad_small: int | None
    has_market: bool
    captured_at: datetime | None
    source: MarketSource | None
    item_count: int

    @classmethod
    def from_rows(cls, station: Station, state: MarketState | None) -> StationMarketView:
        return cls(
            market_id=station.market_id,
            name=station.name,
            station_type=station.station_type,
            is_carrier=station.is_carrier,
            system_address=station.system_address,
            distance_ls=station.distance_ls,
            pad_large=station.pad_large,
            pad_medium=station.pad_medium,
            pad_small=station.pad_small,
            has_market=state is not None,
            captured_at=state.captured_at if state else None,
            source=state.source if state else None,
            item_count=state.item_count if state else 0,
        )

    @property
    def age_seconds(self) -> float | None:
        if self.captured_at is None:
            return None
        return (datetime.now(UTC) - self.captured_at).total_seconds()

    @property
    def age_label(self) -> str:
        return age_label(self.age_seconds)

    @property
    def is_stale(self) -> bool:
        seconds = self.age_seconds
        return seconds is None or seconds > STALE_AFTER_SECONDS

    @property
    def flags_known(self) -> bool:
        """Whether producer/consumer flags in this snapshot were read or defaulted.

        Only a `Market.json` carries them (`D-31`).
        """
        return self.source == MarketSource.journal

    @property
    def pads(self) -> str:
        """Largest pad the station offers, as the system page words it."""
        if self.pad_large:
            return "L"
        if self.pad_medium:
            return "M"
        if self.pad_small:
            return "S"
        return "—"


class SearchRowView(BaseModel):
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
    age_seconds: float

    @classmethod
    def from_hit(cls, hit: SearchHit) -> SearchRowView:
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
            captured_at=hit.captured_at,
            age_seconds=hit.age_seconds,
        )

    @property
    def age_label(self) -> str:
        return age_label(self.age_seconds)

    @property
    def is_stale(self) -> bool:
        return self.age_seconds > STALE_AFTER_SECONDS

    @property
    def pads(self) -> str:
        return "L" if self.pad_large else "—"


class CommodityOptionView(BaseModel):
    """One commodity a search term matched, for the disambiguation list."""

    commodity_id: int
    symbol: str
    display_name: str
    category: str | None
    is_rare: bool
