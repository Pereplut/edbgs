"""A stub EDSM, so no test touches the network.

`EdsmClient` takes an `httpx.AsyncBaseTransport`, which is the seam: a test
hands it a transport that answers from a canned table instead of opening a
socket. That keeps the retry/timeout/failure logic under test — the parts
most likely to be wrong — without making the suite depend on a volunteer-run
service being up.

Response shapes are copied from real EDSM replies rather than invented, so a
change in their format shows up as a parsing failure here rather than in
production.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

# One real-looking system, matching the synthetic journal fixtures so the
# two can be used together (`scripts/make_synthetic_fixtures.py`).
HR_415_ADDRESS = 1178691684707

SYSTEM_SEARCH_RESPONSE: list[dict[str, Any]] = [
    {
        "name": "HR 415",
        "id": 1234,
        "id64": HR_415_ADDRESS,
        "coords": {"x": -87.875, "y": -61.59375, "z": -78.75},
        "coordsLocked": True,
        "information": {
            "allegiance": "Independent",
            "government": "Democracy",
            "faction": "Errantry Alliance of Narvert",
            "factionState": "None",
            "population": 169628655,
            "security": "Low",
            "economy": "Extraction",
            "secondEconomy": "Refinery",
        },
    }
]

AMBIGUOUS_SEARCH_RESPONSE: list[dict[str, Any]] = [
    {
        "name": "Col 285 Sector AB-1",
        "id64": 111111111111,
        "coords": {"x": 1.0, "y": 2.0, "z": 3.0},
        "information": {"population": 100, "allegiance": "Federation"},
    },
    {
        "name": "Col 285 Sector AB-2",
        "id64": 222222222222,
        "coords": {"x": 4.0, "y": 5.0, "z": 6.0},
        "information": {"population": 200, "allegiance": "Empire"},
    },
]

# `lastUpdate` is EDSM's own timestamp for each faction, and it is what the
# backfill stamps observations with — never the time of the request.
FACTIONS_RESPONSE: dict[str, Any] = {
    "id": 1234,
    "id64": HR_415_ADDRESS,
    "name": "HR 415",
    "url": "https://www.edsm.net/en/system/factions/id/1234/name/HR+415",
    "controllingFaction": {
        "id": 77,
        "name": "Errantry Alliance of Narvert",
        "allegiance": "Independent",
        "government": "Democracy",
    },
    "factions": [
        {
            "id": 77,
            "name": "Errantry Alliance of Narvert",
            "allegiance": "Independent",
            "government": "Democracy",
            "influence": 0.590278,
            "state": "None",
            "activeStates": [],
            "recoveringStates": [],
            "pendingStates": [],
            "happiness": "$Faction_HappinessBand2;",
            "isPlayer": False,
            "lastUpdate": 1740769816,
        },
        {
            "id": 78,
            "name": "Movement for Zoquala Future",
            "allegiance": "Federation",
            "government": "Democracy",
            "influence": 0.106151,
            "state": "CivilUnrest",
            "activeStates": [{"state": "CivilUnrest"}],
            "recoveringStates": [],
            "pendingStates": [{"state": "Boom", "trend": 0}],
            "happiness": "$Faction_HappinessBand2;",
            "isPlayer": False,
            "lastUpdate": 1740769816,
        },
    ],
}


def stub_transport(
    *,
    search: Any = None,
    factions: Any = None,
    status_code: int = 200,
    fail_times: int = 0,
) -> httpx.MockTransport:
    """A transport answering the two endpoints this project calls.

    `fail_times` returns a 503 for the first N calls before succeeding, which
    is how the bounded-retry behaviour is exercised without waiting on a real
    flaky service.
    """
    remaining = {"failures": fail_times}

    def handler(request: httpx.Request) -> httpx.Response:
        if remaining["failures"] > 0:
            remaining["failures"] -= 1
            return httpx.Response(503, text="service unavailable")

        if request.url.path.endswith("/factions"):
            payload = FACTIONS_RESPONSE if factions is None else factions
        else:
            payload = SYSTEM_SEARCH_RESPONSE if search is None else search

        if status_code != 200:
            return httpx.Response(status_code, text="nope")
        return httpx.Response(
            200,
            content=json.dumps(payload),
            headers={"content-type": "application/json"},
        )

    return httpx.MockTransport(handler)


def timeout_transport() -> httpx.MockTransport:
    """A transport that always times out."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    return httpx.MockTransport(handler)


def counting_transport(response: Callable[[int], httpx.Response]) -> tuple[
    httpx.MockTransport, dict[str, int]
]:
    """A transport that counts calls, for asserting retry bounds."""
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return response(calls["count"])

    return httpx.MockTransport(handler), calls
