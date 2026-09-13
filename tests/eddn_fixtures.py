"""Canned EDDN messages, so no test opens a ZeroMQ socket.

Frames are built the way the relay sends them — zlib-compressed JSON with a
`$schemaRef`, a `header` and a `message` — from shapes copied out of real
relay traffic. The Live/Legacy pair exists because 06-PLAN.md Phase 4 asks
for exactly that case: "a Live and a Legacy message for the same
`SystemAddress` produce exactly one observation".
"""

from __future__ import annotations

import json
import zlib
from typing import Any

SYSTEM_ADDRESS = 1178691684707
SYSTEM_NAME = "HR 415"

LIVE_VERSION = "4.3.1.0"
LEGACY_VERSION = "3.8.0.407"

FACTIONS: list[dict[str, Any]] = [
    {
        "Name": "Errantry Alliance of Narvert",
        "FactionState": "None",
        "Government": "Democracy",
        "Influence": 0.590278,
        "Allegiance": "Independent",
        "Happiness": "$Faction_HappinessBand2;",
    },
    {
        "Name": "Movement for Zoquala Future",
        "FactionState": "CivilUnrest",
        "Government": "Democracy",
        "Influence": 0.106151,
        "Allegiance": "Federation",
        "Happiness": "$Faction_HappinessBand2;",
        "ActiveStates": [{"State": "CivilUnrest"}],
    },
]


def journal_message(
    *,
    event: str = "FSDJump",
    system_address: int = SYSTEM_ADDRESS,
    system_name: str = SYSTEM_NAME,
    game_version: str = LIVE_VERSION,
    timestamp: str = "2026-03-01T12:00:00Z",
    uploader: str = "abcdef0123456789",
    factions: list[dict[str, Any]] | None = None,
    influence_of_first: float | None = None,
) -> dict[str, Any]:
    """One `journal/1` envelope.

    `gameversion` goes in the header, which is where EDDN puts it and where
    the galaxy gate looks first (`FR-ING-15`).
    """
    body = list(FACTIONS if factions is None else factions)
    if influence_of_first is not None and body:
        body[0] = {**body[0], "Influence": influence_of_first}

    return {
        "$schemaRef": "https://eddn.edcd.io/schemas/journal/1",
        "header": {
            "uploaderID": uploader,
            "softwareName": "E:D Market Connector [Windows]",
            "softwareVersion": "5.11.3",
            "gatewayTimestamp": "2026-03-01T12:00:01.123456Z",
            "gameversion": game_version,
            "gamebuild": "r000000/r0 ",
        },
        "message": {
            "event": event,
            "timestamp": timestamp,
            "StarSystem": system_name,
            "SystemAddress": system_address,
            "StarPos": [-87.875, -61.59375, -78.75],
            "SystemAllegiance": "Independent",
            "SystemEconomy": "$economy_Extraction;",
            "SystemGovernment": "$government_Democracy;",
            "SystemSecurity": "$SYSTEM_SECURITY_low;",
            "Population": 169628655,
            "SystemFaction": {"Name": "Errantry Alliance of Narvert"},
            "Factions": body,
        },
    }


def commodity_message() -> dict[str, Any]:
    """A `commodity/3` envelope — accepted by the filter, stored from Phase 7."""
    return {
        "$schemaRef": "https://eddn.edcd.io/schemas/commodity/3",
        "header": {
            "uploaderID": "abcdef0123456789",
            "softwareName": "E:D Market Connector [Windows]",
            "softwareVersion": "5.11.3",
            "gameversion": LIVE_VERSION,
        },
        "message": {
            "systemName": SYSTEM_NAME,
            "stationName": "Zeppelin Beacon",
            "marketId": 4319465731,
            "timestamp": "2026-03-01T12:00:00Z",
            "commodities": [],
        },
    }


def fabricated_schema_message() -> dict[str, Any]:
    """An envelope on the `/test` schema, which carries fabricated data.

    Not named `test_*`: pytest would collect this helper as a test case
    and warn that it returns a value.
    """
    payload = journal_message()
    payload["$schemaRef"] = "https://eddn.edcd.io/schemas/journal/1/test"
    return payload


def unknown_schema_message() -> dict[str, Any]:
    payload = journal_message()
    payload["$schemaRef"] = "https://eddn.edcd.io/schemas/fssdiscoveryscan/1"
    return payload


def frame(payload: dict[str, Any]) -> bytes:
    """Compress an envelope the way the relay does."""
    return zlib.compress(json.dumps(payload).encode("utf-8"))
