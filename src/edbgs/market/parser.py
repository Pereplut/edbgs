"""Parsing `Market.json` into a snapshot the ingest layer can apply.

Implements the parsing half of `FR-MKT-01` and the `Market.json` row of
04-DATA-MODEL.md's event mapping.

`Market.json` is not a journal. It is a single JSON object the game
overwrites every time a commander opens a commodity market, and the journal
itself carries only a `Market` *stub* naming the `MarketID` with no prices
in it (2,203 stubs in the corpus, which is why the file had to be supplied
separately). So this module is a second entry point rather than a stage of
the journal parser — but it produces the same kind of value, a plain
snapshot, and `edbgs.market.ingest` is the only thing that writes.

**Nothing here keys on a localised string** (`FR-ING-17`, `D-14`, domain
rule 11). `Name_Localised` is `Platine` on a French client and `Platinum` on
an English one; `Name` is the same symbol on both. The localised text is
carried as display sugar and is never matched, joined or looked up.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

CARRIER_STATION_TYPE: Final = "fleetcarrier"
"""`StationType` for a fleet carrier, lowercased for comparison.

`FR-MKT-03` is decided from this and never from the shape of the market:
the sample carrier market is structurally identical to a Coriolis's
(04-DATA-MODEL.md "Notes from the sample data").
"""


class MarketParseError(Exception):
    """A file that could not be read as a `Market.json`.

    Carries a message written for whoever uploaded it, because that is where
    it is rendered — the upload page reports rejections per file
    (`FR-ING-02`), and "validation error" tells a pilot nothing.
    """


def normalise_symbol(raw: str) -> str:
    """Reduce a commodity symbol to the key the two sources agree on.

    The journal decorates the symbol; EDDN's `commodity/3` writes the bare
    word for the same commodity and carries **no numeric id at all**.
    Neither spelling is wrong and neither is going to change, so the join
    between them is this normalisation (`D-31`): the leading marker, the
    trailing `_name` and the trailing semicolon come off, and the result is
    lowercased.

    This is a symbol-to-symbol mapping, not a name lookup: it strips the
    game's own decoration and nothing else, so it stays safe under domain
    rule 11 where matching `Name_Localised` would not.
    """
    text = raw.strip().lower()
    return text.removeprefix("$").removesuffix(";").removesuffix("_name")


class MarketItemPayload(BaseModel):
    """One `Items[]` entry of a `Market.json`."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    commodity_id: int = Field(alias="id")
    symbol: str = Field(alias="Name")
    name_localised: str | None = Field(default=None, alias="Name_Localised")
    category_symbol: str | None = Field(default=None, alias="Category")
    category_localised: str | None = Field(default=None, alias="Category_Localised")
    buy_price: int = Field(default=0, alias="BuyPrice")
    sell_price: int = Field(default=0, alias="SellPrice")
    mean_price: int = Field(default=0, alias="MeanPrice")
    stock_bracket: int | None = Field(default=None, alias="StockBracket")
    demand_bracket: int | None = Field(default=None, alias="DemandBracket")
    stock: int = Field(default=0, alias="Stock")
    demand: int = Field(default=0, alias="Demand")
    is_consumer: bool = Field(default=False, alias="Consumer")
    is_producer: bool = Field(default=False, alias="Producer")
    is_rare: bool = Field(default=False, alias="Rare")


class MarketFile(BaseModel):
    """The whole `Market.json`, as the game writes it."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    timestamp: datetime
    market_id: int = Field(alias="MarketID")
    station_name: str | None = Field(default=None, alias="StationName")
    station_type: str | None = Field(default=None, alias="StationType")
    system_name: str | None = Field(default=None, alias="StarSystem")
    items: list[MarketItemPayload] = Field(default_factory=list, alias="Items")

    @field_validator("timestamp")
    @classmethod
    def _aware_utc(cls, value: datetime) -> datetime:
        """Domain rule 2: a naive datetime reaching the DB is a test failure."""
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class SnapshotItem:
    """One commodity line, normalised and ready to write.

    `carries_reference` says whether this line can describe the commodity
    itself, as opposed to only pricing it. A `Market.json` line carries the
    name, category and rarity; an EDDN `commodity/3` line carries none of
    them. Without the distinction the ingest layer would refresh
    `commodity` from an EDDN message and overwrite a good display name with
    a null — a downgrade dressed up as an update.
    """

    commodity_id: int
    symbol: str
    lookup_key: str
    name: str | None
    category_symbol: str | None
    category: str | None
    is_rare: bool
    carries_reference: bool
    buy_price: int
    sell_price: int
    mean_price: int
    stock: int
    demand: int
    stock_bracket: int | None
    demand_bracket: int | None
    is_producer: bool
    is_consumer: bool


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """One station's market at one moment, from one source.

    `is_carrier` is `None` when the source did not say. EDDN's `commodity/3`
    does not carry a `StationType`, and a market whose carrier status is
    unknown must not be guessed at — `FR-MKT-03` keeps carriers out of
    default views, and a wrong `false` would put one in front of every
    pilot. `ingest` resolves the unknown against the existing `station` row
    instead, and refuses the snapshot when there is no row to resolve it
    from.
    """

    market_id: int
    captured_at: datetime
    station_name: str | None
    station_type: str | None
    system_name: str | None
    items: tuple[SnapshotItem, ...]

    @property
    def is_carrier(self) -> bool | None:
        if self.station_type is None:
            return None
        return self.station_type.strip().lower() == CARRIER_STATION_TYPE


def looks_like_market_file(filename: str, data: bytes) -> bool:
    """Cheap discrimination between a `Market.json` and a journal file.

    The upload form takes both (05-API.md `POST /upload`: "Multi-file journal
    / `Market.json` upload"), so something has to decide which parser a file
    belongs to. The filename alone is not enough — a commander may rename it,
    and a journal is `.log` — so the name rules out a journal and the first
    bytes are the evidence: a journal is newline-delimited objects whose
    first line is a `Fileheader`, a `Market.json` is one object carrying
    `MarketID` and `Items`.
    """
    if filename.strip().lower().endswith(".log"):
        return False
    if not data[:4096].lstrip().startswith(b"{"):
        return False
    return b"\"MarketID\"" in data[:4096] and b"\"Items\"" in data[:8192]


def parse_market_file(data: bytes) -> MarketSnapshot:
    """Read a `Market.json` into a snapshot, or explain why it is not one.

    Raises `MarketParseError` with a message meant for the uploader.
    """
    if not data.strip():
        raise MarketParseError("The file is empty.")
    try:
        decoded = json.loads(data.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise MarketParseError("The file is not UTF-8 text.") from exc
    except json.JSONDecodeError as exc:
        raise MarketParseError(
            f"The file is not valid JSON (line {exc.lineno}, column {exc.colno})."
        ) from exc

    if not isinstance(decoded, dict):
        raise MarketParseError("A Market.json holds a single JSON object.")
    return snapshot_from_mapping(decoded)


def snapshot_from_mapping(payload: dict[str, Any]) -> MarketSnapshot:
    """Build a snapshot from an already-decoded `Market.json` object."""
    try:
        parsed = MarketFile.model_validate(payload)
    except ValidationError as exc:
        missing = ", ".join(
            str(error["loc"][0]) for error in exc.errors() if error["type"] == "missing"
        )
        if missing:
            raise MarketParseError(
                f"This does not look like a Market.json — no {missing}."
            ) from exc
        raise MarketParseError("This file could not be read as a Market.json.") from exc

    if not parsed.items:
        raise MarketParseError(
            "That market has no commodity list. Open the market in-game and "
            "upload the file the game writes afterwards."
        )

    # Keyed by commodity id: a malformed file listing the same commodity
    # twice would otherwise violate `market_item`'s primary key at flush
    # time, turning a bad upload into a failed transaction rather than a
    # rejected file.
    by_id: dict[int, SnapshotItem] = {}
    for item in parsed.items:
        by_id[item.commodity_id] = SnapshotItem(
            commodity_id=item.commodity_id,
            symbol=item.symbol,
            lookup_key=normalise_symbol(item.symbol),
            name=item.name_localised,
            category_symbol=item.category_symbol,
            category=item.category_localised,
            is_rare=item.is_rare,
            carries_reference=True,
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

    return MarketSnapshot(
        market_id=parsed.market_id,
        captured_at=parsed.timestamp,
        station_name=parsed.station_name,
        station_type=parsed.station_type,
        system_name=parsed.system_name,
        items=tuple(by_id.values()),
    )
