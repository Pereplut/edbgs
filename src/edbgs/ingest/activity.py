"""Deriving activity rows from action events.

Implements FR-ATR-01 and the "Combat and crime" / "Trade and exploration" /
"Missions" rows of 04-DATA-MODEL.md's event mapping. One activity row is
"type, magnitude, beneficiary faction, harmed faction, system, tick".

Three rules govern everything here.

**Magnitude carries a unit.** A bounty is credits, a cargo sale is credits
but a `MarketSell` magnitude is *profit* rather than gross, and a crime is a
count. Storing them all as bare numbers would let an attribution model add a
bounty to a tonne of cargo, which is how such a model becomes nonsense.

**Beneficiary and harmed are different columns.** `direction` in the
attribution model is `+1` for the beneficiary and `-1` for the harmed party
(03-ARCHITECTURE.md), so an event that helps one faction by hurting another
produces one row naming both, not two rows.

**`RedeemVoucher` goes to the redeeming station's faction** (`D-21`), which
the event does not name: its `Factions[]` lists the factions that *issued*
the vouchers. The beneficiary is resolved from where the commander was
standing, via the timeline's `MarketID` and the station's controlling
faction. That resolution can fail — the station may be unknown — and when it
does the row is written with no beneficiary rather than with the wrong one.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.derive import PARSER_VERSION, FactionCache
from edbgs.models.bgs import Activity
from edbgs.models.enums import ActivityType, ActivityUnit
from edbgs.models.galaxy import Station

logger = logging.getLogger(__name__)

# Events that produce activity rows, and the type each maps to. Events whose
# type depends on the payload (`RedeemVoucher`) are absent and handled below.
SIMPLE_TYPES: dict[str, tuple[ActivityType, ActivityUnit]] = {
    "Bounty": (ActivityType.bounty_issued, ActivityUnit.credits),
    "FactionKillBond": (ActivityType.combat_bond_issued, ActivityUnit.credits),
    "CapShipBond": (ActivityType.capship_bond, ActivityUnit.credits),
    "PayBounties": (ActivityType.fine_paid, ActivityUnit.credits),
    "PayFines": (ActivityType.fine_paid, ActivityUnit.credits),
    "CommitCrime": (ActivityType.crime_committed, ActivityUnit.occurrences),
    "Died": (ActivityType.died, ActivityUnit.occurrences),
    "MarketSell": (ActivityType.trade_sell, ActivityUnit.credits),
    "MarketBuy": (ActivityType.trade_buy, ActivityUnit.credits),
    "MultiSellExplorationData": (ActivityType.cartographics, ActivityUnit.credits),
    "SellExplorationData": (ActivityType.cartographics, ActivityUnit.credits),
    "SellOrganicData": (ActivityType.exobiology, ActivityUnit.credits),
    "SellMicroResources": (ActivityType.bartender_sale, ActivityUnit.credits),
    "SearchAndRescue": (ActivityType.search_rescue, ActivityUnit.credits),
}

# `RedeemVoucher.Type` is mixed-case in the real data — `bounty`, `CombatBond`,
# `trade`, `settlement`, `codex` — so it is matched case-insensitively
# (04-DATA-MODEL.md "Notes from the sample data").
VOUCHER_TYPES: dict[str, ActivityType] = {
    "bounty": ActivityType.bounty_redeemed,
    "combatbond": ActivityType.bond_redeemed,
    "settlement": ActivityType.bounty_redeemed,
    "trade": ActivityType.bounty_redeemed,
    "codex": ActivityType.bounty_redeemed,
}


@dataclass(frozen=True, slots=True)
class DerivedActivity:
    """One activity row before it is written."""

    activity_type: ActivityType
    unit: ActivityUnit
    magnitude: float
    beneficiary_faction_id: int | None
    harmed_faction_id: int | None
    details: dict[str, Any] | None = None


async def station_faction_at(
    session: AsyncSession, market_id: int | None
) -> int | None:
    """The controlling faction of the station a commander was standing on.

    `D-21`'s mechanism. Returns None when the station is unknown, which is a
    real outcome rather than an error: a voucher redeemed at a station no
    journal has described yet has no defensible beneficiary, and guessing one
    would put influence on a faction that may not be there.
    """
    if market_id is None:
        return None
    return (
        await session.execute(
            select(Station.controlling_faction_id).where(Station.market_id == market_id)
        )
    ).scalar_one_or_none()


async def derive_activities(
    session: AsyncSession,
    *,
    event: str,
    payload: dict[str, Any],
    market_id: int | None,
    factions: FactionCache,
) -> list[DerivedActivity]:
    """Map one action event to zero or more activity rows.

    Zero is a normal outcome: an event whose factions are unknown, or whose
    payload does not carry what the mapping needs, produces nothing rather
    than a row with invented fields.
    """
    if event == "Bounty":
        return await _bounty(session, payload, factions)
    if event == "RedeemVoucher":
        return await _redeem_voucher(session, payload, market_id, factions)
    if event == "FactionKillBond":
        return await _kill_bond(session, payload, factions)
    if event in SIMPLE_TYPES:
        return await _simple(session, event, payload, market_id, factions)
    return []


async def _bounty(
    session: AsyncSession, payload: dict[str, Any], factions: FactionCache
) -> list[DerivedActivity]:
    """`Bounty` — beneficiary from `Rewards[].Faction`, harmed from `VictimFaction`.

    One row per rewarded faction: a single kill can pay several, and each is
    a separate contribution to a separate faction's standing.
    """
    victim = payload.get("VictimFaction")
    harmed_id = (
        await factions.id_for(session, victim)
        if isinstance(victim, str) and victim
        else None
    )

    rows: list[DerivedActivity] = []
    rewards = payload.get("Rewards")
    if isinstance(rewards, list):
        for reward in rewards:
            if not isinstance(reward, dict):
                continue
            name = reward.get("Faction")
            amount = reward.get("Reward")
            if not isinstance(name, str) or not name or not isinstance(amount, int | float):
                continue
            faction_id = await factions.id_for(session, name)
            if faction_id is None:
                continue
            rows.append(
                DerivedActivity(
                    activity_type=ActivityType.bounty_issued,
                    unit=ActivityUnit.credits,
                    magnitude=float(amount),
                    beneficiary_faction_id=faction_id,
                    harmed_faction_id=harmed_id,
                )
            )
    return rows


async def _kill_bond(
    session: AsyncSession, payload: dict[str, Any], factions: FactionCache
) -> list[DerivedActivity]:
    """`FactionKillBond` — war and civil war score."""
    awarding = payload.get("AwardingFaction")
    victim = payload.get("VictimFaction")
    reward = payload.get("Reward")
    if not isinstance(awarding, str) or not awarding or not isinstance(reward, int | float):
        return []

    beneficiary_id = await factions.id_for(session, awarding)
    harmed_id = (
        await factions.id_for(session, victim)
        if isinstance(victim, str) and victim
        else None
    )
    if beneficiary_id is None:
        return []
    return [
        DerivedActivity(
            activity_type=ActivityType.combat_bond_issued,
            unit=ActivityUnit.credits,
            magnitude=float(reward),
            beneficiary_faction_id=beneficiary_id,
            harmed_faction_id=harmed_id,
        )
    ]


async def _redeem_voucher(
    session: AsyncSession,
    payload: dict[str, Any],
    market_id: int | None,
    factions: FactionCache,
) -> list[DerivedActivity]:
    """`RedeemVoucher` — the beneficiary is the **redeeming station's** faction.

    `D-21`. The event's `Factions[]` names the factions that issued the
    vouchers, which is not where the influence lands; that is decided by
    where they were cashed in. The issuers are kept in `details` because they
    are real information, just not the beneficiary.
    """
    voucher_type = payload.get("Type")
    kind = VOUCHER_TYPES.get(
        voucher_type.lower() if isinstance(voucher_type, str) else "",
        ActivityType.bounty_redeemed,
    )
    amount = payload.get("Amount")
    if not isinstance(amount, int | float):
        return []

    beneficiary_id = await station_faction_at(session, market_id)
    if beneficiary_id is None:
        logger.debug(
            "activity.voucher_without_station",
            extra={"market_id": market_id, "type": voucher_type},
        )

    issuers = [
        entry.get("Faction")
        for entry in (payload.get("Factions") or [])
        if isinstance(entry, dict) and isinstance(entry.get("Faction"), str)
    ]
    return [
        DerivedActivity(
            activity_type=kind,
            unit=ActivityUnit.credits,
            magnitude=float(amount),
            beneficiary_faction_id=beneficiary_id,
            harmed_faction_id=None,
            details={"voucher_type": voucher_type, "issuing_factions": issuers},
        )
    ]


async def _simple(
    session: AsyncSession,
    event: str,
    payload: dict[str, Any],
    market_id: int | None,
    factions: FactionCache,
) -> list[DerivedActivity]:
    """Events whose beneficiary is the station's or the named faction."""
    activity_type, unit = SIMPLE_TYPES[event]

    magnitude = _magnitude_for(event, payload)
    if magnitude is None:
        return []

    beneficiary_id: int | None = None
    harmed_id: int | None = None

    named = payload.get("Faction")
    if isinstance(named, str) and named:
        beneficiary_id = await factions.id_for(session, named)
    elif event in {
        "MarketSell",
        "MarketBuy",
        "MultiSellExplorationData",
        "SellExplorationData",
        "SellOrganicData",
        "SellMicroResources",
        "SearchAndRescue",
    }:
        # 04-DATA-MODEL.md: "beneficiary = station faction". These events name
        # no faction, so the station standing under the commander is it.
        beneficiary_id = await station_faction_at(session, market_id)

    if event == "CommitCrime":
        # A crime harms the faction it was committed against; the mapping
        # says "negative for system controlling faction".
        victim = payload.get("Faction")
        if isinstance(victim, str) and victim:
            harmed_id = await factions.id_for(session, victim)
            beneficiary_id = None

    return [
        DerivedActivity(
            activity_type=activity_type,
            unit=unit,
            magnitude=magnitude,
            beneficiary_faction_id=beneficiary_id,
            harmed_faction_id=harmed_id,
        )
    ]


def _magnitude_for(event: str, payload: dict[str, Any]) -> float | None:
    """What this event's magnitude counts, per 04-DATA-MODEL.md."""
    if event == "MarketSell":
        # "magnitude = profit (`TotalSale - Count*AvgPricePaid`)" — gross
        # revenue would rank a break-even haul with a profitable one.
        total = payload.get("TotalSale")
        count = payload.get("Count")
        paid = payload.get("AvgPricePaid")
        if isinstance(total, int | float) and isinstance(count, int | float):
            cost = count * paid if isinstance(paid, int | float) else 0
            return float(total - cost)
        return None
    if event == "MarketBuy":
        total = payload.get("TotalCost")
        return float(total) if isinstance(total, int | float) else None
    if event in {"CommitCrime", "Died"}:
        return 1.0
    for key in ("TotalReward", "Reward", "Amount", "TotalEarnings", "BaseValue", "Bounty"):
        value = payload.get(key)
        if isinstance(value, int | float):
            return float(value)
    return None


async def write_activities(
    session: AsyncSession,
    rows: list[DerivedActivity],
    *,
    cmdr_id: int,
    system_address: int | None,
    occurred_at: datetime,
    raw_event_id: int | None,
    journal_file_id: int | None,
    mission_row_id: int | None = None,
) -> int:
    """Insert derived activity rows.

    `tick_id` is left NULL: assignment is the reconciler's job, because a
    tick detected later must be able to claim rows written before it existed
    (03-ARCHITECTURE.md).
    """
    for row in rows:
        session.add(
            Activity(
                cmdr_id=cmdr_id,
                tick_id=None,
                system_address=system_address,
                beneficiary_faction_id=row.beneficiary_faction_id,
                harmed_faction_id=row.harmed_faction_id,
                activity_type=row.activity_type,
                magnitude=row.magnitude,
                unit=row.unit,
                occurred_at=occurred_at,
                raw_event_id=raw_event_id,
                journal_file_id=journal_file_id,
                mission_row_id=mission_row_id,
                parser_version=PARSER_VERSION,
                details=row.details,
            )
        )
    return len(rows)
