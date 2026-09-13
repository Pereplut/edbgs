"""Rolling one tick's activity up into what it explains.

Implements `FR-ATR-07` (observed delta, explained score, residual per tick
per system per faction), `FR-ATR-08` (the score is ordinal and directional)
and `FR-ATR-10` (journal values diverging from EDDN are flagged for officer
review rather than overwriting, and a quarantined CMDR's rows leave the
model). The weights and the score-to-share mapping live in
`edbgs.bgs.weights`; this module is the query and the write.

Three properties worth keeping true:

- **Recomputing is safe.** `attribution` is a rollup, so a tick's rows are
  deleted and rewritten rather than merged into. A merge would let a row
  computed under an older `model_version` survive beside a newer one for the
  same cell, which is the failure mode the version column exists to prevent.
- **Quarantined commanders contribute nothing.** `FR-ATR-10` requires that
  quarantining a CMDR removes their rows from attribution. That is enforced
  in the query rather than by deleting anything: the activity rows stay,
  their provenance stays, and lifting the quarantine restores them on the
  next recomputation.
- **A cell with no activity still gets a row**, with the whole delta as
  residual. "A tick with no recorded activity shows the full delta as
  residual, labelled as unaccounted" (06-PLAN.md) is only assertable if the
  row exists to say it.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs.weights import MODEL_VERSION, contribution, residual_for, scaled_magnitude
from edbgs.models.bgs import Activity, Attribution, PresenceTick, Tick
from edbgs.models.enums import ActivityType, ActivityUnit, ObservationSource
from edbgs.models.galaxy import PresenceObservation
from edbgs.models.identity import Cmdr

logger = logging.getLogger(__name__)

DIVERGENCE_TOLERANCE = 0.02
"""Two influence points between our journals and EDDN for the same cell.

`FR-ATR-10` says "beyond tolerance" without naming one. Influence is a
fraction in `[0, 1]`, so this is two percentage points — comfortably above
the rounding and timing noise between two observations of the same tick, and
well below any movement a squadron would care about. A module constant
rather than a setting, because changing it changes what "divergent" means,
which is a decision rather than a deployment detail.
"""


@dataclass(frozen=True, slots=True)
class AttributionResult:
    """What one tick's attribution produced."""

    tick_id: int
    cells: int
    cells_with_activity: int
    cells_divergent: int


@dataclass
class _Cell:
    """The accumulating score for one `(system, faction)` pair."""

    score: float = 0.0
    activity_count: int = 0
    # activity type -> count, total magnitude, unit, weighted subtotal.
    breakdown: dict[str, dict[str, Any]] = field(default_factory=dict)

    def add(
        self,
        activity_type: ActivityType,
        magnitude: float,
        unit: ActivityUnit,
        *,
        direction: int,
    ) -> None:
        value = contribution(activity_type, magnitude, unit, direction=direction)
        self.score += value
        self.activity_count += 1
        entry = self.breakdown.setdefault(
            activity_type.value,
            {"count": 0, "magnitude": 0.0, "unit": unit.value, "score": 0.0},
        )
        entry["count"] = int(entry["count"]) + 1
        entry["magnitude"] = float(entry["magnitude"]) + magnitude
        entry["score"] = float(entry["score"]) + value
        # Recorded so the panel can show why a large credit total scored
        # modestly, rather than leaving the reader to guess at the divisor.
        entry["scaled"] = scaled_magnitude(float(entry["magnitude"]), unit)


async def _score_cells(session: AsyncSession, tick_id: int) -> dict[tuple[int, int], _Cell]:
    """Weighted score per `(system, faction)` for one tick of activity.

    One pass over the tick's activity rows. Each row contributes `+` to the
    faction it named as beneficiary and `-` to the one it harmed, which is
    where `direction` in the architecture's formula comes from: it is
    structural, not a property of the activity type.
    """
    statement = (
        select(
            Activity.system_address,
            Activity.beneficiary_faction_id,
            Activity.harmed_faction_id,
            Activity.activity_type,
            Activity.magnitude,
            Activity.unit,
        )
        .join(Cmdr, Cmdr.id == Activity.cmdr_id)
        .where(
            Activity.tick_id == tick_id,
            Activity.system_address.is_not(None),
            # `FR-ATR-10`: a quarantined commander leaves the model.
            Cmdr.quarantined_at.is_(None),
        )
    )

    cells: dict[tuple[int, int], _Cell] = defaultdict(_Cell)
    rows = await session.execute(statement)
    for system_address, beneficiary_id, harmed_id, activity_type, magnitude, unit in rows:
        if system_address is None:
            continue
        for faction_id, direction in ((beneficiary_id, 1), (harmed_id, -1)):
            if faction_id is None:
                continue
            cells[(int(system_address), int(faction_id))].add(
                activity_type, float(magnitude), unit, direction=direction
            )
    return dict(cells)


async def _divergences(session: AsyncSession, tick: Tick) -> dict[tuple[int, int], float]:
    """Journal-versus-EDDN influence disagreement per cell, within one tick.

    `FR-ATR-10`: journals are user-editable and unverifiable, so where both
    sources saw the same cell in the same tick, the gap between them is the
    only cross-check available. Compares the *latest* observation from each
    source inside the window — comparing averages would let one stale EDDN
    row drag a real disagreement back under tolerance.
    """
    latest = (
        select(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.source,
            func.max(PresenceObservation.observed_at).label("observed_at"),
        )
        .where(
            PresenceObservation.observed_at >= tick.window_start,
            PresenceObservation.observed_at < tick.window_end,
            PresenceObservation.influence.is_not(None),
            PresenceObservation.source.in_(
                [ObservationSource.journal, ObservationSource.eddn]
            ),
        )
        .group_by(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.source,
        )
        .subquery("latest")
    )
    statement = select(
        PresenceObservation.system_address,
        PresenceObservation.faction_id,
        PresenceObservation.source,
        PresenceObservation.influence,
    ).join(
        latest,
        (PresenceObservation.system_address == latest.c.system_address)
        & (PresenceObservation.faction_id == latest.c.faction_id)
        & (PresenceObservation.source == latest.c.source)
        & (PresenceObservation.observed_at == latest.c.observed_at),
    )

    seen: dict[tuple[int, int], dict[ObservationSource, float]] = defaultdict(dict)
    for system_address, faction_id, source, influence in await session.execute(statement):
        if influence is None:
            continue
        seen[(int(system_address), int(faction_id))][source] = float(influence)

    gaps: dict[tuple[int, int], float] = {}
    for key, values in seen.items():
        journal = values.get(ObservationSource.journal)
        eddn = values.get(ObservationSource.eddn)
        if journal is None or eddn is None:
            continue
        gaps[key] = journal - eddn
    return gaps


async def attribute_tick(session: AsyncSession, tick: Tick) -> AttributionResult:
    """Compute and store `attribution` for every resolved cell of one tick.

    Driven by `presence_tick` rather than by the activity: the question the
    panel answers is "what happened to this faction, and how much of it can
    we account for", and a cell nobody flew in still has an answer — all of
    it is unaccounted.
    """
    cells = await _score_cells(session, tick.id)
    gaps = await _divergences(session, tick)

    resolved = await session.execute(
        select(
            PresenceTick.system_address,
            PresenceTick.faction_id,
            PresenceTick.influence_delta,
        ).where(PresenceTick.tick_id == tick.id)
    )

    payload: list[dict[str, Any]] = []
    with_activity = 0
    divergent = 0
    for system_address, faction_id, influence_delta in resolved:
        key = (int(system_address), int(faction_id))
        cell = cells.get(key)
        score = cell.score if cell else 0.0
        delta = float(influence_delta) if influence_delta is not None else None
        gap = gaps.get(key)
        is_divergent = gap is not None and abs(gap) > DIVERGENCE_TOLERANCE
        if cell is not None:
            with_activity += 1
        if is_divergent:
            divergent += 1
        payload.append(
            {
                "tick_id": tick.id,
                "system_address": key[0],
                "faction_id": key[1],
                "observed_delta": delta,
                "explained_score": score,
                "residual": residual_for(score, delta),
                "activity_count": cell.activity_count if cell else 0,
                "breakdown": cell.breakdown if cell else None,
                "model_version": MODEL_VERSION,
                "is_divergent": is_divergent,
                "divergence": gap,
            }
        )

    # Delete and rewrite: attribution is a pure function of the activity and
    # the resolved presences, so recomputation must be able to remove a cell
    # that no longer qualifies, which a merge cannot do.
    await session.execute(delete(Attribution).where(Attribution.tick_id == tick.id))
    if payload:
        await session.execute(insert(Attribution), payload)

    if divergent:
        logger.warning(
            "attribution.divergence_flagged",
            extra={"tick_id": tick.id, "cells": divergent},
        )
    return AttributionResult(
        tick_id=tick.id,
        cells=len(payload),
        cells_with_activity=with_activity,
        cells_divergent=divergent,
    )


async def attribute_all(
    session: AsyncSession, *, limit: int | None = None
) -> list[AttributionResult]:
    """Attribute the most recent ticks, newest first.

    Bounded by the caller because the worker runs this on a cron and the
    whole history does not change every hour. Newest-first is safe here,
    unlike in the resolver: attribution reads each tick's own delta and does
    not chain, so nothing depends on going forwards.
    """
    statement = select(Tick).order_by(Tick.window_start.desc())
    if limit is not None:
        statement = statement.limit(limit)
    ticks = list((await session.execute(statement)).scalars().all())
    return [await attribute_tick(session, tick) for tick in ticks]


async def attribution_for_tick(
    session: AsyncSession, tick_id: int, *, system_addresses: set[int] | None = None
) -> list[Attribution]:
    """Every attributed cell of one tick, for the panel."""
    statement = select(Attribution).where(Attribution.tick_id == tick_id)
    if system_addresses is not None:
        if not system_addresses:
            return []
        statement = statement.where(Attribution.system_address.in_(system_addresses))
    return list((await session.execute(statement)).scalars().all())


async def divergent_cells(
    session: AsyncSession, *, system_addresses: set[int] | None = None, limit: int = 100
) -> list[Attribution]:
    """Cells flagged for officer review (`FR-ATR-10`), newest tick first."""
    statement = (
        select(Attribution)
        .join(Tick, Tick.id == Attribution.tick_id)
        .where(Attribution.is_divergent)
        .order_by(Tick.window_start.desc())
        .limit(limit)
    )
    if system_addresses is not None:
        if not system_addresses:
            return []
        statement = statement.where(Attribution.system_address.in_(system_addresses))
    return list((await session.execute(statement)).scalars().all())
