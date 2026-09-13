"""The storage whitelist, and the fields stripped before storage.

Implements FR-ING-11 and NFR-PRIV-01. CLAUDE.md domain rule 5: "The
whitelist in `04-DATA-MODEL.md §Event mapping` is exhaustive. Adding an
event to storage requires adding it there first." This module is the code
side of that table and nothing else may decide what gets stored.

The distinction that matters: `WHITELIST` decides whether an event is
*stored at all*; `POSITION_EVENTS` decides whether it also writes a thin
timeline row; `STRIPPED_FIELDS` decides what is removed from an event that
is stored. Credits never reach the database, "not even inside a raw payload"
(CLAUDE.md domain rule 6) — which is why stripping happens here, at parse
time, before a row is constructed, rather than being filtered on read.
"""

from __future__ import annotations

from typing import Any, Final

# ---------------------------------------------------------------------------
# What is stored (04-DATA-MODEL.md "Event → table mapping")
# ---------------------------------------------------------------------------

POSITION_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "Location",
        "FSDJump",
        "CarrierJump",
        "Docked",
        "Undocked",
        "SupercruiseExit",
        "ApproachBody",
    }
)
"""Events that establish where a commander is.

These are the one exception to "discard unmonitored" (`D-09`, `AS-03`): a
jump through an unmonitored system determines the context of every event
after it, so a thin timeline row is written even when the system is not
monitored (`NFR-PRIV-02`).
"""

PRESENCE_EVENTS: Final[frozenset[str]] = frozenset(
    {"Location", "FSDJump", "CarrierJump", "Docked"}
)
"""Events carrying faction presence data — `Factions[]` or `StationFaction`."""

MISSION_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "MissionAccepted",
        "MissionCompleted",
        "MissionFailed",
        "MissionAbandoned",
        "Missions",
    }
)

COMBAT_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "Bounty",
        "FactionKillBond",
        "CapShipBond",
        "RedeemVoucher",
        "PayBounties",
        "PayFines",
        "CommitCrime",
        "Died",
    }
)

TRADE_EVENTS: Final[frozenset[str]] = frozenset(
    {
        "MarketSell",
        "MarketBuy",
        "MultiSellExplorationData",
        "SellExplorationData",
        "SellOrganicData",
        "SellMicroResources",
        "SearchAndRescue",
        "Market",
    }
)

IDENTITY_EVENTS: Final[frozenset[str]] = frozenset(
    {"Fileheader", "Commander", "LoadGame", "SquadronStartup"}
)
"""Events that identify the commander rather than describe the galaxy.

These carry no system at all, so the monitoring filter has nothing to test
them against, and dropping them would discard the `FID` binding the whole
file depends on (`FR-AUTH-05`, 04-DATA-MODEL.md "Identity"). They are stored
regardless of what is monitored — and stripped first, which is why
`LoadGame` can be kept at all (`NFR-PRIV-01`).
"""

WHITELIST: Final[frozenset[str]] = (
    POSITION_EVENTS | MISSION_EVENTS | COMBAT_EVENTS | TRADE_EVENTS | IDENTITY_EVENTS
)
"""Every event that may be persisted. Anything else is dropped at Stage 4."""

EVENTS_WITHOUT_SYSTEM: Final[frozenset[str]] = frozenset(
    {
        "Bounty",
        "RedeemVoucher",
        "MissionCompleted",
        "MissionFailed",
        "MultiSellExplorationData",
        "SellMicroResources",
        "MarketSell",
        "PayFines",
    }
)
"""Events that carry no system and must be placed from the timeline.

Listed in 03-ARCHITECTURE.md Stage 3. Not used to gate anything — context
resolution runs for every event without a system of its own — but named here
because these are the events that make the timeline table necessary at all.
"""

# ---------------------------------------------------------------------------
# What is removed from events that are stored (NFR-PRIV-01)
# ---------------------------------------------------------------------------

STRIPPED_FIELDS: Final[frozenset[str]] = frozenset(
    {
        # Money, in every event that reports it.
        "Credits",
        "Balance",
        "Loan",
        "CargoCapacity",
        # Ship and loadout identity.
        "Ship",
        "Ship_Localised",
        "ShipID",
        "ShipName",
        "ShipIdent",
        "FuelLevel",
        "FuelCapacity",
        # Personal detail with no BGS meaning.
        "GameMode",
        "Group",
        "Odyssey",
        "Horizons",
    }
)
"""Fields removed from any stored payload, wherever they appear.

`LoadGame` is kept only for FID and CMDR-name binding, "with credits and
ship fields stripped at parse time, before the row is constructed"
(03-ARCHITECTURE.md Stage 4).
"""

EXPLICITLY_DROPPED: Final[frozenset[str]] = frozenset(
    {
        "ReceiveText",
        "SendText",
        "Friends",
        "Music",
        "Materials",
        "MaterialCollected",
        "ShipLocker",
        "Loadout",
        "StoredShips",
        "Cargo",
        "CargoTransfer",
        "Statistics",
        "Rank",
        "Progress",
        "Reputation",
        "EngineerProgress",
        "Powerplay",
        "NpcCrewPaidWage",
        "ReservoirReplenished",
        "ShipTargeted",
        "FSSSignalDiscovered",
        "SAASignalsFound",
        "Scan",
        "RefuelAll",
        "RepairAll",
        "UnderAttack",
        "ColonisationConstructionDepot",
        "ColonisationContribution",
    }
)
"""Named in 04-DATA-MODEL.md "Explicitly dropped".

Redundant with "not in `WHITELIST`" — anything absent from the whitelist is
dropped anyway. It exists so that a test can assert these specific names
never reach storage, and so that adding one of them to the whitelist by
accident collides with an explicit statement that it must not be there.
"""


def is_whitelisted(event_name: str) -> bool:
    return event_name in WHITELIST


def strip_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Return `payload` without any stripped field, recursively.

    Recursive because credits and ship fields appear nested as well as at the
    top level, and a rule that only covers the top level is a rule that holds
    until the first event that nests one.
    """
    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        if key in STRIPPED_FIELDS:
            continue
        if isinstance(value, dict):
            cleaned[key] = strip_payload(value)
        elif isinstance(value, list):
            cleaned[key] = [
                strip_payload(item) if isinstance(item, dict) else item for item in value
            ]
        else:
            cleaned[key] = value
    return cleaned
