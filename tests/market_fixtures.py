"""Fixtures for the Phase 7 market tests.

The real `Market.json` (`MarketID 4319465731`, `Zeppelin Beacon`, 354 items)
is the anchor: 06-PLAN.md names it by id and item count as Phase 7's first
acceptance criterion, and 04-DATA-MODEL.md describes it. Everything else
here is *derived* from that file rather than hand-written, so the shapes
under test stay the shapes the game actually writes.

Two variants are synthesised, because the real corpus cannot supply them:

- a **non-English** copy, for the commodity half of `FR-ING-17`. 06-PLAN.md
  defers that assertion from Phase 2 to "the phases that create those
  tables", and this is one of them. Only the `*_Localised` fields change,
  which is precisely the point: a French client must produce byte-identical
  `commodity` and `market_item` rows.
- a **carrier** copy, for `FR-MKT-03`. The sample carrier market in the same
  session has the identical shape to the Coriolis one (04-DATA-MODEL.md
  "Notes from the sample data"), which is exactly why `is_carrier` is
  decided from `StationType` and never from the data.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKETS = REPO_ROOT / "tests" / "fixtures" / "markets"
MARKET_JSON = MARKETS / "Market.json"

# The file 06-PLAN.md names, and what it contains.
SAMPLE_MARKET_ID = 4319465731
SAMPLE_STATION = "Zeppelin Beacon"
SAMPLE_SYSTEM = "Col 285 Sector OX-U d2-45"
SAMPLE_ITEM_COUNT = 354

# `tests/fixtures/` is gitignored and supplied out of band, so a bare clone
# has no market corpus. Skipping with a reason beats 40 identical
# FileNotFoundErrors that say nothing about what is missing or why.
requires_market_fixture = pytest.mark.skipif(
    not MARKET_JSON.exists(),
    reason=(
        f"{MARKET_JSON} is missing. tests/fixtures/ is gitignored and "
        f"supplied out of band; see the README."
    ),
)


def market_payload() -> dict[str, Any]:
    """The supplied `Market.json`, decoded."""
    decoded: dict[str, Any] = json.loads(MARKET_JSON.read_text(encoding="utf-8-sig"))
    return decoded


def market_bytes() -> bytes:
    return MARKET_JSON.read_bytes()


def with_timestamp(payload: dict[str, Any], moment: datetime) -> dict[str, Any]:
    """The same market, captured at a different moment."""
    copied = deepcopy(payload)
    copied["timestamp"] = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return copied


def hours_after(payload: dict[str, Any], hours: float) -> dict[str, Any]:
    """The same market, captured `hours` later than the supplied one."""
    original = datetime.strptime(payload["timestamp"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=UTC
    )
    return with_timestamp(payload, original + timedelta(hours=hours))


def as_carrier(payload: dict[str, Any], *, market_id: int = 3700000000) -> dict[str, Any]:
    """The same commodity table, written by a fleet carrier (`FR-MKT-03`).

    Only the station identity changes. That is the fixture making
    04-DATA-MODEL.md's point: nothing in `Items[]` distinguishes a carrier,
    so anything deciding `is_carrier` from the data would get this wrong.
    """
    copied = deepcopy(payload)
    copied["MarketID"] = market_id
    copied["StationName"] = "X9K-59Z"
    copied["StationType"] = "FleetCarrier"
    return copied


def localised(payload: dict[str, Any]) -> dict[str, Any]:
    """The same market as written by a non-English client (`FR-ING-17`).

    Every `*_Localised` string is replaced; no symbol and no id moves. A
    parser that keys on display text produces different rows from this file
    than from its English twin, which is the failure the test is looking for.
    """
    copied = deepcopy(payload)
    copied["StarSystem"] = payload["StarSystem"]
    for item in copied["Items"]:
        if "Name_Localised" in item:
            item["Name_Localised"] = f"[fr] {item['Name_Localised']}"
        if "Category_Localised" in item:
            item["Category_Localised"] = f"[fr] {item['Category_Localised']}"
    return copied


def eddn_commodities(payload: dict[str, Any], *, limit: int = 5) -> list[dict[str, Any]]:
    """`Items[]` re-expressed the way EDDN `commodity/3` writes them.

    Lowercase bare symbols, no numeric id, no producer/consumer flags, no
    rarity — the absences `D-31` is about.
    """
    lines: list[dict[str, Any]] = []
    for item in payload["Items"][:limit]:
        symbol = str(item["Name"])
        lines.append(
            {
                "name": symbol.removeprefix("$").removesuffix(";").removesuffix("_name"),
                "meanPrice": item["MeanPrice"],
                "buyPrice": item["BuyPrice"],
                "stock": item["Stock"],
                "stockBracket": item["StockBracket"],
                "sellPrice": item["SellPrice"],
                "demand": item["Demand"],
                "demandBracket": item["DemandBracket"],
            }
        )
    return lines
