"""The mission lifecycle.

Implements FR-ATR-02 through FR-ATR-06 and `UC-09`.

The whole difficulty is that a mission's two halves arrive separately and in
either order. `UC-09`: accepted on day 1, completed on day 4, in different
files — and "if files arrive in reverse order, the completion is recorded
first with `origin_unknown = true`, and the later `MissionAccepted` backfills
the origin without changing attribution".

That last clause is the design. Attribution hangs off the **completion**
timestamp (`FR-ATR-03`), so a late-arriving accept may fill in the giver,
origin and expiry, but must never move the effects to a different tick. The
functions below are therefore split by which half they handle, and the
accept path deliberately does not touch `resolved_at` or the effects.

Everything here is keyed `(cmdr_id, mission_id)` — the game's id, scoped to
the commander, because mission ids are only unique per commander.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.ingest.derive import FactionCache
from edbgs.ingest.influence import influence_changes
from edbgs.models.bgs import Mission, MissionEffect
from edbgs.models.enums import MissionState

logger = logging.getLogger(__name__)

# `AS-04`: "Unresolved missions are retained until `expires_at + 10 days`,
# falling back to `accepted_at + 10 days`". Answer 9 said ten days; some
# missions have a 28-day expiry, so a flat ten days from acceptance would
# discard missions that are still live.
EXPIRY_GRACE = timedelta(days=10)

RESOLVED_STATES = frozenset(
    {MissionState.completed, MissionState.failed, MissionState.abandoned}
)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _load(session: AsyncSession, cmdr_id: int, mission_id: int) -> Mission | None:
    return (
        await session.execute(
            select(Mission).where(
                Mission.cmdr_id == cmdr_id, Mission.mission_id == mission_id
            )
        )
    ).scalars().first()


async def record_accepted(
    session: AsyncSession,
    *,
    cmdr_id: int,
    payload: dict[str, Any],
    system_address: int | None,
    raw_event_id: int | None,
    factions: FactionCache,
) -> Mission | None:
    """Handle a `MissionAccepted`.

    Two cases. Normally this creates the mission. But when the completion
    arrived first (`UC-09` 5), the row already exists as `completed` with
    `origin_unknown = true`, and this **backfills the origin without changing
    attribution** — the state, the resolution time and the effects are left
    exactly as the completion set them.
    """
    mission_id = payload.get("MissionID")
    if not isinstance(mission_id, int):
        return None

    giver = payload.get("Faction")
    giver_id = (
        await factions.id_for(session, giver) if isinstance(giver, str) and giver else None
    )
    target = payload.get("TargetFaction")
    target_id = (
        await factions.id_for(session, target)
        if isinstance(target, str) and target
        else None
    )

    existing = await _load(session, cmdr_id, mission_id)
    accepted_at = _parse_timestamp(payload.get("timestamp"))
    expires_at = _parse_timestamp(payload.get("Expiry"))

    if existing is not None:
        # The completion beat the accept here. Fill in what only the accept
        # knows and touch nothing else.
        existing.origin_unknown = False
        existing.giver_faction_id = existing.giver_faction_id or giver_id
        existing.target_faction_id = existing.target_faction_id or target_id
        existing.origin_system_address = existing.origin_system_address or system_address
        existing.accepted_at = existing.accepted_at or accepted_at
        existing.expires_at = existing.expires_at or expires_at
        existing.name = existing.name or _as_str(payload.get("Name"))
        existing.localised_name = existing.localised_name or _as_str(
            payload.get("LocalisedName")
        )
        existing.influence_reward = existing.influence_reward or _as_str(
            payload.get("Influence")
        )
        existing.reputation_reward = existing.reputation_reward or _as_str(
            payload.get("Reputation")
        )
        existing.raw_accept_event_id = existing.raw_accept_event_id or raw_event_id
        logger.info(
            "mission.origin_backfilled",
            extra={"cmdr_id": cmdr_id, "mission_id": mission_id, "state": existing.state.value},
        )
        return existing

    mission = Mission(
        cmdr_id=cmdr_id,
        mission_id=mission_id,
        name=_as_str(payload.get("Name")),
        localised_name=_as_str(payload.get("LocalisedName")),
        giver_faction_id=giver_id,
        target_faction_id=target_id,
        origin_system_address=system_address,
        destination_system_address=None,
        origin_unknown=False,
        state=MissionState.accepted,
        accepted_at=accepted_at,
        expires_at=expires_at,
        influence_reward=_as_str(payload.get("Influence")),
        reputation_reward=_as_str(payload.get("Reputation")),
        raw_accept_event_id=raw_event_id,
    )
    session.add(mission)
    await session.flush()
    return mission


async def record_resolution(
    session: AsyncSession,
    *,
    cmdr_id: int,
    payload: dict[str, Any],
    state: MissionState,
    system_address: int | None,
    raw_event_id: int | None,
    factions: FactionCache,
) -> Mission | None:
    """Handle a `MissionCompleted` / `Failed` / `Abandoned`.

    Creates the row when the accept has not arrived, with `origin_unknown =
    true` (`FR-ATR-06`: "A `MissionCompleted` whose `MissionAccepted` was
    never uploaded is still recorded"). Whether the accept ever arrives or
    not, this is the event attribution hangs off.
    """
    mission_id = payload.get("MissionID")
    if not isinstance(mission_id, int):
        return None

    resolved_at = _parse_timestamp(payload.get("timestamp"))
    giver = payload.get("Faction")
    giver_id = (
        await factions.id_for(session, giver) if isinstance(giver, str) and giver else None
    )

    mission = await _load(session, cmdr_id, mission_id)
    if mission is None:
        mission = Mission(
            cmdr_id=cmdr_id,
            mission_id=mission_id,
            name=_as_str(payload.get("Name")),
            localised_name=_as_str(payload.get("LocalisedName")),
            giver_faction_id=giver_id,
            origin_system_address=None,
            # The accept is what carries the origin; without it there is
            # nothing to record but the fact that it is missing.
            origin_unknown=True,
            state=state,
            resolved_at=resolved_at,
            raw_resolve_event_id=raw_event_id,
        )
        session.add(mission)
        await session.flush()
    else:
        mission.state = state
        mission.resolved_at = resolved_at
        mission.raw_resolve_event_id = raw_event_id
        mission.giver_faction_id = mission.giver_faction_id or giver_id
        mission.name = mission.name or _as_str(payload.get("Name"))
        mission.localised_name = mission.localised_name or _as_str(
            payload.get("LocalisedName")
        )

    destination = payload.get("DestinationSystem")
    if isinstance(destination, str) and destination and mission.destination_system_address is None:
        # Only a name is available here; the address is resolved later from
        # `star_system` if it is ever seen (`D-03` — names are display only,
        # so nothing is keyed on this).
        pass

    if state is MissionState.completed:
        await _record_effects(
            session, mission=mission, payload=payload, factions=factions
        )

    return mission


async def _record_effects(
    session: AsyncSession,
    *,
    mission: Mission,
    payload: dict[str, Any],
    factions: FactionCache,
) -> int:
    """Store `FactionEffects[]` as signed influence changes (`D-22`).

    `FR-ATR-04`: "`MissionCompleted.FactionEffects[]` is the primary
    influence signal; mission-type heuristics are a fallback only when it is
    absent." All 2,464 completions in the corpus carry it, so the fallback
    has never been needed — and is not written, because an untested fallback
    is worse than an honest gap.

    The reading rule is `edbgs.ingest.influence`: the sign comes from
    `Influence[].Trend`, never from `Effects[].Trend`.
    """
    faction_effects = payload.get("FactionEffects")
    if not isinstance(faction_effects, list):
        return 0

    # Rewrite rather than append: a re-derivation of the same event must not
    # double the effects.
    existing = (
        await session.execute(
            select(MissionEffect).where(MissionEffect.mission_row_id == mission.id)
        )
    ).scalars().all()
    for row in existing:
        await session.delete(row)

    written = 0
    for entry in faction_effects:
        if not isinstance(entry, dict):
            continue
        faction_name = entry.get("Faction")
        if not isinstance(faction_name, str) or not faction_name:
            continue
        faction_id = await factions.id_for(session, faction_name)
        if faction_id is None:
            continue

        # `Effects[]` describes what happened; `Influence[]` says by how much
        # and where. An entry can have the second without the first.
        effect_symbol = None
        effects = entry.get("Effects")
        if isinstance(effects, list) and effects and isinstance(effects[0], dict):
            effect_symbol = _as_str(effects[0].get("Effect"))

        for change in influence_changes(entry):
            session.add(
                MissionEffect(
                    mission_row_id=mission.id,
                    system_address=change.system_address,
                    faction_id=faction_id,
                    effect=effect_symbol,
                    influence_delta=change.delta,
                    trend=change.trend,
                )
            )
            written += 1

    return written


async def expire_missions(
    session: AsyncSession, *, now: datetime | None = None
) -> list[Mission]:
    """Mark unresolved missions `expired` once their grace period is over.

    `FR-ATR-05` / `AS-04`: `expires_at + 10 days`, falling back to
    `accepted_at + 10 days` when no expiry is known. A mission is expired
    **not before** that — 06-PLAN.md states the "not before" explicitly, and
    it is the half that a naive implementation gets wrong by using the
    expiry alone.
    """
    now = now or datetime.now(UTC)
    candidates = (
        await session.execute(
            select(Mission).where(Mission.state == MissionState.accepted)
        )
    ).scalars().all()

    expired: list[Mission] = []
    for mission in candidates:
        deadline = mission.expires_at or mission.accepted_at
        if deadline is None:
            # Neither timestamp known: there is no defensible moment to
            # expire it, so it stays accepted rather than being guessed at.
            continue
        if now >= deadline + EXPIRY_GRACE:
            mission.state = MissionState.expired
            expired.append(mission)

    if expired:
        logger.info("mission.expired", extra={"count": len(expired)})
    return expired


def _as_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None
