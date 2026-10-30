"""EDDN `commodity/3` messages, turned into the same snapshot as a file.

Implements the storage half of `FR-ING-06` for `commodity/3`, which Phase 4
subscribed to and counted without storing ("their tables arrive in Phase 7,
so storing them would mean inventing a shape the spec has not settled").
The tables exist now, so the counter becomes a write.

`commodity/3` is not a `Market.json` with different capitalisation. It
differs in two ways that decide how this module works, and both are
recorded in `D-31`:

- **It carries no numeric commodity id.** The journal writes a decorated
  symbol and a game id; EDDN writes the bare symbol and no id at all. Since
  `commodity.id` *is* the game id, an EDDN line can only be stored for a
  commodity some `Market.json` has already introduced. Unknown symbols are
  counted and skipped, and they stop being unknown the moment anyone uploads
  a market file — one file carries the whole commodity list (the sample has
  354 of them).
- **It carries no `SystemAddress` and no `StationType`.** So the monitoring
  filter cannot be applied to the message directly, and the carrier flag
  cannot be read from it. Both are resolved through `marketId`, which *is* a
  key (domain rule 1): an unknown station means the message is skipped
  rather than stored as a possible carrier in a possibly unmonitored system.

The net effect is that EDDN fills in markets for stations the squadron
already knows, which is exactly `UC-14` applied to prices.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.market.parser import MarketSnapshot, SnapshotItem, normalise_symbol
from edbgs.models.market import Commodity


class CommodityIndex:
    """Symbol-to-id map for resolving EDDN lines, held in the subscriber.

    Bounded by the number of commodities in the game — a few hundred — and
    not by the number of messages seen, which is what keeps the subscriber's
    memory flat over 24 h under full relay load (06-PLAN.md Phase 4).
    """

    def __init__(self) -> None:
        self._by_key: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._by_key)

    async def refresh(self, session: AsyncSession) -> int:
        """Reload from `commodity`. Returns how many entries are held."""
        rows = (await session.execute(select(Commodity.id, Commodity.symbol))).all()
        self._by_key = {normalise_symbol(symbol): identifier for identifier, symbol in rows}
        return len(self._by_key)

    def resolve(self, symbol: str) -> int | None:
        """Game id for an EDDN commodity name, or None if never seen."""
        return self._by_key.get(normalise_symbol(symbol))


class EddnCommodity(BaseModel):
    """One entry of a `commodity/3` `commodities[]` array."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    symbol: str = Field(alias="name")
    buy_price: int = Field(default=0, alias="buyPrice")
    sell_price: int = Field(default=0, alias="sellPrice")
    mean_price: int = Field(default=0, alias="meanPrice")
    stock: int = Field(default=0, alias="stock")
    demand: int = Field(default=0, alias="demand")
    stock_bracket: int | None = Field(default=None, alias="stockBracket")
    demand_bracket: int | None = Field(default=None, alias="demandBracket")

    @field_validator("stock_bracket", "demand_bracket", mode="before")
    @classmethod
    def _bracket_or_none(cls, value: Any) -> int | None:
        """EDDN allows a bracket to be the empty string, meaning "not given".

        Carrier markets are where this shows up. An empty string is not a
        zero bracket — zero means "none in stock", absent means the sender
        did not know — so it becomes NULL rather than 0.
        """
        return value if isinstance(value, int) and not isinstance(value, bool) else None


class EddnCommodityMessage(BaseModel):
    """The `message` half of a `commodity/3` envelope."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    timestamp: datetime
    market_id: int = Field(alias="marketId")
    station_name: str | None = Field(default=None, alias="stationName")
    system_name: str | None = Field(default=None, alias="systemName")
    # Not part of every sender's payload; read when present, never assumed.
    station_type: str | None = Field(default=None, alias="stationType")
    commodities: list[EddnCommodity] = Field(default_factory=list)

    @field_validator("timestamp")
    @classmethod
    def _aware_utc(cls, value: datetime) -> datetime:
        """Domain rule 2: a naive datetime reaching the DB is a test failure."""
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def snapshot_from_commodity_message(
    payload: dict[str, Any], *, index: CommodityIndex
) -> tuple[MarketSnapshot | None, int]:
    """Build a snapshot from one `commodity/3` message.

    Returns the snapshot (or `None` when nothing in it could be resolved)
    and the number of commodity lines skipped because their symbol has never
    been seen in a `Market.json`.

    `is_producer` and `is_consumer` are `False` throughout: `commodity/3`
    carries no such flags, and deriving them from stock and demand would
    invent an economy fact the message does not state. The station page
    shows the pair only for a journal-sourced snapshot, so a reader is never
    shown an inferred flag as though it were read.
    """
    try:
        message = EddnCommodityMessage.model_validate(payload)
    except ValidationError:
        return None, 0

    items: dict[int, SnapshotItem] = {}
    unknown = 0
    for entry in message.commodities:
        commodity_id = index.resolve(entry.symbol)
        if commodity_id is None:
            unknown += 1
            continue
        items[commodity_id] = SnapshotItem(
            commodity_id=commodity_id,
            symbol=entry.symbol,
            lookup_key=normalise_symbol(entry.symbol),
            # Left to the commodity row a `Market.json` already wrote: EDDN
            # has no display name or category to offer, and overwriting good
            # text with None would be a downgrade.
            name=None,
            category_symbol=None,
            category=None,
            is_rare=False,
            carries_reference=False,
            buy_price=entry.buy_price,
            sell_price=entry.sell_price,
            mean_price=entry.mean_price,
            stock=entry.stock,
            demand=entry.demand,
            stock_bracket=entry.stock_bracket,
            demand_bracket=entry.demand_bracket,
            is_producer=False,
            is_consumer=False,
        )

    if not items:
        return None, unknown

    return (
        MarketSnapshot(
            market_id=message.market_id,
            captured_at=message.timestamp,
            station_name=message.station_name,
            station_type=message.station_type,
            system_name=message.system_name,
            items=tuple(items.values()),
        ),
        unknown,
    )
