"""Resolving observations into `presence_tick`, and reassigning on correction.

Implements FR-BGS-08 ("the resolved per-tick value follows source
precedence"), FR-BGS-09 (conflicting observations retained, the UI can show
a value is disputed) and the reconciler 03-ARCHITECTURE.md requires:
"Assignment is recomputed when a tick's window is later corrected — so tick
assignment is a nullable FK plus a background reconciler, not something
written once at ingest."

The resolution rule is the same one Phase 3 applied per cell, now applied
per cell *per tick*: among the observations falling inside the tick's
window, the highest `observed_at` wins, and on a tie the lower `source_rank`
— journals over EDDN over EDSM (`D-02`).

`influence_delta` is computed here against the previous tick's resolved
value. That is the only place a delta is defensible: `FR-BGS-01` asks for a
series "bucketed by tick", and a difference between two arbitrary
observations is a different quantity wearing the same name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.models.bgs import Activity, MissionEffect, PresenceTick, Tick
from edbgs.models.enums import ObservationSource
from edbgs.models.galaxy import PresenceObservation

logger = logging.getLogger(__name__)

RESOLVER_VERSION = 1
"""Bumped when resolution changes meaning, so rows can be told apart."""


@dataclass(frozen=True, slots=True)
class ResolveResult:
    """What one tick's resolution produced."""

    tick_id: int
    cells_resolved: int
    cells_disputed: int


async def resolve_tick(session: AsyncSession, tick: Tick) -> ResolveResult:
    """Resolve every `(system, faction)` cell observed within one tick.

    Rewrites the tick's rows rather than merging into them: resolution is a
    pure function of the observations, so recomputing it must produce the
    same answer whether or not it has been run before, and a merge would let
    a stale row from an earlier run survive a change of rule.
    """
    statement = (
        select(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.id,
            PresenceObservation.influence,
            PresenceObservation.state,
            PresenceObservation.active_states,
            PresenceObservation.pending_states,
            PresenceObservation.recovering_states,
            PresenceObservation.happiness,
            PresenceObservation.is_controlling,
            PresenceObservation.source,
            PresenceObservation.observed_at,
            PresenceObservation.source_rank,
        )
        .where(
            PresenceObservation.observed_at >= tick.window_start,
            PresenceObservation.observed_at < tick.window_end,
        )
        .order_by(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.observed_at.desc(),
            PresenceObservation.source_rank.asc(),
        )
    )
    rows = [tuple(row) for row in await session.execute(statement)]

    previous = await _previous_values(session, tick)

    winners: dict[tuple[int, int], tuple[Any, ...]] = {}
    values_seen: dict[tuple[int, int], set[float | None]] = {}
    for row in rows:
        key = (int(row[0]), int(row[1]))
        # The query is ordered by the precedence rule, so the first row seen
        # for a key is the winner and later ones are the losers it beat.
        winners.setdefault(key, row)
        values_seen.setdefault(key, set()).add(row[3])

    await session.execute(delete(PresenceTick).where(PresenceTick.tick_id == tick.id))

    payload: list[dict[str, object]] = []
    disputed = 0
    for key, row in winners.items():
        system_address, faction_id = key
        influence = row[3]
        # `FR-BGS-09`: more than one distinct value observed inside the same
        # tick means sources disagree. The losing rows stay in
        # `presence_observation`; this flag is how a view can say so.
        is_disputed = len({value for value in values_seen[key] if value is not None}) > 1
        disputed += int(is_disputed)

        earlier = previous.get(key)
        delta = (
            influence - earlier
            if influence is not None and earlier is not None
            else None
        )

        payload.append(
            {
                "tick_id": tick.id,
                "system_address": system_address,
                "faction_id": faction_id,
                "influence": influence,
                "influence_delta": delta,
                "state": row[4],
                "active_states": row[5],
                "pending_states": row[6],
                "recovering_states": row[7],
                "happiness": row[8],
                "is_controlling": row[9],
                "resolved_from_observation_id": row[2],
                "resolved_source": row[10],
                "is_disputed": is_disputed,
                "resolver_version": RESOLVER_VERSION,
            }
        )

    if payload:
        await session.execute(pg_insert(PresenceTick).values(payload))

    logger.info(
        "tick.resolved",
        extra={"tick_id": tick.id, "cells": len(payload), "disputed": disputed},
    )
    return ResolveResult(tick_id=tick.id, cells_resolved=len(payload), cells_disputed=disputed)


async def _previous_values(
    session: AsyncSession, tick: Tick
) -> dict[tuple[int, int], float]:
    """The previous tick's resolved influence per cell, for the delta.

    The *previous tick*, not the previous observation: a delta is a per-tick
    quantity. A cell with no previous tick has no delta rather than a delta
    of zero — a first sighting is not "no change".
    """
    previous_tick = (
        await session.execute(
            select(Tick)
            .where(Tick.window_end <= tick.window_start)
            .order_by(Tick.window_end.desc())
            .limit(1)
        )
    ).scalars().first()
    if previous_tick is None:
        return {}

    rows = await session.execute(
        select(
            PresenceTick.system_address,
            PresenceTick.faction_id,
            PresenceTick.influence,
        ).where(
            PresenceTick.tick_id == previous_tick.id,
            PresenceTick.influence.is_not(None),
        )
    )
    return {
        (int(system_address), int(faction_id)): float(influence)
        for system_address, faction_id, influence in rows
    }


async def resolve_all(
    session: AsyncSession, *, since: datetime | None = None
) -> list[ResolveResult]:
    """Resolve every tick from `since` onwards, oldest first.

    Order matters: each tick's `influence_delta` is measured against the one
    before it, so resolving out of order would compute deltas from values
    that have not been written yet.
    """
    statement = select(Tick).order_by(Tick.window_start)
    if since is not None:
        statement = statement.where(Tick.window_end > since)
    ticks = list((await session.execute(statement)).scalars().all())
    return [await resolve_tick(session, tick) for tick in ticks]


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """How many rows changed tick when windows were corrected."""

    activities_reassigned: int
    mission_effects_reassigned: int


async def assign_activity_ticks(
    session: AsyncSession, *, only_unassigned: bool = False
) -> int:
    """Bucket activity rows into the tick containing their timestamp.

    Assignment is by containment of `occurred_at` in `[window_start,
    window_end)`. Rows outside every window keep `tick_id = NULL` rather than
    being forced into the nearest one — an action before the first detected
    tick genuinely has no tick, and pretending otherwise would put it in
    somebody's attribution.
    """
    containing_tick = (
        select(Tick.id)
        .where(
            Tick.window_start <= Activity.occurred_at,
            Tick.window_end > Activity.occurred_at,
        )
        .limit(1)
        .correlate(Activity)
        .scalar_subquery()
    )
    statement = (
        update(Activity).values(tick_id=containing_tick).returning(Activity.id)
    )
    if only_unassigned:
        statement = statement.where(Activity.tick_id.is_(None))
    return len((await session.execute(statement)).scalars().all())


async def assign_mission_effect_ticks(session: AsyncSession) -> int:
    """Bucket mission effects by the *completion* timestamp (`FR-ATR-03`).

    "A mission's influence effect is attributed at the **completion**
    timestamp, to the tick containing it" — not at acceptance, which may be
    weeks earlier and in a different tick entirely.

    Both subqueries are explicitly correlated to `mission_effect`. Without
    that, SQLAlchemy adds `mission_effect` to the inner FROM, the subquery
    stops being per-row and Postgres refuses it with "more than one row
    returned by a subquery used as an expression" — which at least fails
    loudly rather than assigning the wrong tick.
    """
    from edbgs.models.bgs import Mission

    resolved_at = (
        select(Mission.resolved_at)
        .where(Mission.id == MissionEffect.mission_row_id)
        .correlate(MissionEffect)
        .scalar_subquery()
    )
    containing_tick = (
        select(Tick.id)
        .where(Tick.window_start <= resolved_at, Tick.window_end > resolved_at)
        .limit(1)
        .correlate(MissionEffect)
        .scalar_subquery()
    )

    result = await session.execute(
        update(MissionEffect).values(tick_id=containing_tick).returning(MissionEffect.id)
    )
    return len(result.scalars().all())


async def reconcile(session: AsyncSession) -> ReconcileResult:
    """Recompute every tick assignment.

    Run after a tick window is corrected or a new tick is detected. Cheap
    enough to run wholesale: the alternative is tracking which rows *might*
    have moved, which is more state to get wrong than the query costs.
    """
    activities = await assign_activity_ticks(session)
    effects = await assign_mission_effect_ticks(session)
    logger.info(
        "tick.reconciled",
        extra={"activities": activities, "mission_effects": effects},
    )
    return ReconcileResult(
        activities_reassigned=activities, mission_effects_reassigned=effects
    )


async def correct_tick_window(
    session: AsyncSession,
    tick: Tick,
    *,
    window_start: datetime,
    window_end: datetime,
) -> ReconcileResult:
    """Move a tick's window and reassign everything that depended on it.

    06-PLAN.md Phase 5: "Correcting a tick window reassigns the affected
    activity rows." Resolution is redone too — the set of observations inside
    the window has changed, so the resolved values and their deltas have.
    """
    tick.window_start = window_start
    tick.window_end = window_end
    await session.flush()

    await resolve_all(session)
    return await reconcile(session)


async def resolved_source_counts(session: AsyncSession, tick_id: int) -> dict[str, int]:
    """Which sources won a tick's cells. Used by the tick view."""
    rows = await session.execute(
        select(PresenceTick.resolved_source, PresenceTick.tick_id).where(
            PresenceTick.tick_id == tick_id
        )
    )
    counts: dict[str, int] = {}
    for source, _tick_id in rows:
        name = source.value if isinstance(source, ObservationSource) else "unknown"
        counts[name] = counts.get(name, 0) + 1
    return counts
