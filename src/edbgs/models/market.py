"""Market tables: the commodity reference, and the latest snapshot per station.

Implements FR-MKT-01/02/03 and 04-DATA-MODEL.md "Market".

Three properties are load-bearing:

- **Latest only** (`FR-MKT-02`, `D-10`). `market_state` is keyed by
  `market_id` alone, so a station has exactly one snapshot and there is no
  way to accumulate history by accident. Price history, if it is ever
  wanted, is a new insert-only `market_item_history` table and none of the
  read paths here change.
- **Carriers are flagged, not hidden at write time** (`FR-MKT-03`). A
  carrier market is ingested and stored like any other; `station.is_carrier`
  is what keeps it out of default views and out of every BGS calculation.
  Deciding carrier-ness from `StationType` rather than from the data is
  domain rule 3's neighbour: the sample carrier market is structurally
  identical to a Coriolis's (04-DATA-MODEL.md "Notes from the sample data").
- **Commodities are keyed by game id and symbol, never by display name**
  (`FR-ING-17`, `D-14`, domain rule 11). `Name_Localised` from a French
  client says `Platine`; the symbol says `$platinum_name;` in every locale.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base, pg_enum
from edbgs.models.enums import MarketSource


class Commodity(Base):
    """One tradeable commodity, keyed by the game's own numeric id.

    `symbol` is the journal spelling (`$platinum_name;`). EDDN writes the
    same commodity as a bare `platinum`, so the two are reconciled through
    `edbgs.market.parser.normalise_symbol` rather than by storing a second
    column — see `D-31`.
    """

    __tablename__ = "commodity"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    symbol: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(120))
    category_symbol: Mapped[str | None] = mapped_column(String(120))
    category: Mapped[str | None] = mapped_column(String(120))
    is_rare: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    __table_args__ = (
        # The commodity search matches on display name; the index keeps that
        # from being a sequential scan over every commodity in the game.
        Index("ix_commodity_name", "name"),
    )


class MarketState(Base):
    """The latest market snapshot for one station (`FR-MKT-02`).

    `captured_at` is the moment the *game* wrote the file, not the moment we
    received it: an upload of yesterday's `Market.json` must not displace a
    snapshot taken this morning. `edbgs.market.ingest` compares against this
    column and rejects the older file with a message.
    """

    __tablename__ = "market_state"

    market_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("station.market_id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[MarketSource] = mapped_column(
        pg_enum(MarketSource, "market_source"), nullable=False
    )
    # Null for EDDN (the uploader is a stranger) and for a browser upload of
    # a bare `Market.json`, which carries no commander of its own — the file
    # has no `FID` and guessing one from the uploader's bindings would
    # attribute a market to whichever commander happened to be bound first.
    cmdr_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="SET NULL")
    )
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class MarketItem(Base):
    """One commodity line of one station's market.

    Written as a transactional delete-and-insert per station
    (04-DATA-MODEL.md): a market that stops stocking a commodity must lose
    the row, and merging would leave the old line behind forever.
    """

    __tablename__ = "market_item"

    market_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("market_state.market_id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    commodity_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("commodity.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    buy_price: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    sell_price: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    mean_price: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    stock: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    demand: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    stock_bracket: Mapped[int | None] = mapped_column(SmallInteger)
    demand_bracket: Mapped[int | None] = mapped_column(SmallInteger)
    is_producer: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    is_consumer: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    __table_args__ = (
        # `FR-MKT-05` asks "who buys" and "who sells" for one commodity. Both
        # are partial: a market with no demand is not an answer to "who
        # buys", and the partial indexes keep the scan proportional to the
        # stations that actually trade the commodity rather than to every
        # market row in the database (04-DATA-MODEL.md "Market").
        Index(
            "ix_market_item_commodity_id_demand",
            "commodity_id",
            text("demand DESC"),
            postgresql_where=text("demand > 0"),
        ),
        Index(
            "ix_market_item_commodity_id_stock",
            "commodity_id",
            text("stock DESC"),
            postgresql_where=text("stock > 0"),
        ),
    )
