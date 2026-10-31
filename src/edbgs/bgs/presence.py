"""Resolving the current presence of each faction in a system.

Implements FR-BGS-01/03/08 for the Phase 3 views, and FR-TEN-02 — every
query here takes a `Principal` or a squadron already resolved through one.

**What "current" means before ticks exist.** 04-DATA-MODEL.md puts the
resolved per-tick value in `presence_tick`, "the table every UI query
reads", and Phase 5 builds it. Until then these queries resolve straight
from `presence_observation` using the precedence rule from
03-ARCHITECTURE.md: for each `(system, faction)` cell take the highest
`observed_at`, and on a tie the lower `source_rank` — journals over EDDN
over EDSM (`D-02`).

That is the same rule `presence_tick` will apply, just per cell rather than
per tick, so Phase 5 replaces the source of these reads without changing
what they mean. `influence_delta` is deliberately absent: a delta is a
per-tick quantity, and inventing one from "the previous observation" would
be a different number wearing the same name (`FR-BGS-01`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    PresenceObservation,
    StarSystem,
    Station,
)
from edbgs.models.tenancy import Squadron


@dataclass(frozen=True, slots=True)
class ResolvedPresence:
    """One faction's current presence in one system."""

    system_address: int
    system_name: str | None
    faction_id: int
    faction_name: str
    influence: float | None
    state: str | None
    active_states: list[str]
    pending_states: list[str]
    recovering_states: list[str]
    happiness: str | None
    is_controlling: bool
    observed_at: datetime
    source: str

    @property
    def age_seconds(self) -> float:
        """Every observed value carries its age (`FR-UI-05`, 05-API.md)."""
        return (datetime.now(UTC) - self.observed_at).total_seconds()


def _latest_per_cell(
    *scope: ColumnElement[bool],
) -> Select[tuple[int, int, int]]:
    """Pick the winning observation id for each `(system, faction)` cell.

    `DISTINCT ON` rather than a window function or a correlated subquery:
    Postgres does exactly this job in one index-ordered pass, and the
    ordering *is* the precedence rule, written once.

    **`scope` is not optional in practice, and the reason is measured**
    (`NFR-PERF-01`). This subquery used to take no filter: callers narrowed
    the *outer* query instead, which meant every system page ran `DISTINCT ON`
    across the whole of `presence_observation` and then threw away all but
    four rows. With 200 systems and 12 months of ticks - 286,525 observations
    - that was a sequential scan plus a 12 MB external merge sort, 255 ms of
    it, on every render; under 20 concurrent users the page took **45
    seconds** at p95 against a 500 ms budget.

    Pushing the same predicate in here lets `ix_presence_observation_system_
    faction_observed` do the work: the identical result in 2.5 ms, a hundred
    times faster, with no new index - the index was always there and the query
    simply could not reach it. Anything calling this without a scope reverts
    to the slow shape, so add the filter here rather than on the result.

    **The pushdown is only sound for predicates on the partition columns**
    - `system_address` and `faction_id`, which is what all three callers
    pass. Filtering on those cannot change which row wins a cell, because
    `DISTINCT ON` already groups by exactly them: narrowing to one system
    removes whole cells, never a cell's winner. A predicate on anything else
    - `influence > 0.5`, `source`, an `observed_at` range - would change the
    answer rather than only the cost, by hiding the real winner and promoting
    a row that lost. Such a filter belongs on the *outer* query, where
    `_presence_rows` also applies it.
    """
    statement = (
        select(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.id,
        )
        .distinct(PresenceObservation.system_address, PresenceObservation.faction_id)
        .order_by(
            PresenceObservation.system_address,
            PresenceObservation.faction_id,
            PresenceObservation.observed_at.desc(),
            # On a tie, the more trustworthy source wins (`D-02`).
            PresenceObservation.source_rank.asc(),
        )
    )
    return statement.where(*scope) if scope else statement


def _presence_rows(
    *scope: ColumnElement[bool],
) -> Select[tuple[PresenceObservation, Faction, StarSystem]]:
    """The winning observation per cell, with its faction and system.

    `scope` is applied to the inner `DISTINCT ON` **and** to the outer query.
    Both, deliberately: the inner one is what makes it fast (see
    `_latest_per_cell`), and the outer one is what keeps it correct if a
    caller ever passes a predicate the subquery cannot narrow on.

    The `StarSystem` join is outer — a system can have observations before
    anything names it — so the third column is None in practice even though
    SQLAlchemy types it as the model.
    """
    latest = _latest_per_cell(*scope).subquery("latest")
    statement = (
        select(PresenceObservation, Faction, StarSystem)
        .join(latest, latest.c.id == PresenceObservation.id)
        .join(Faction, Faction.id == PresenceObservation.faction_id)
        .outerjoin(
            StarSystem, StarSystem.system_address == PresenceObservation.system_address
        )
    )
    return statement.where(*scope) if scope else statement


def _to_resolved(
    observation: PresenceObservation, faction: Faction, system: StarSystem | None
) -> ResolvedPresence:
    return ResolvedPresence(
        system_address=observation.system_address,
        system_name=system.name if system is not None else None,
        faction_id=faction.id,
        faction_name=faction.name,
        influence=observation.influence,
        state=observation.state,
        active_states=list(observation.active_states or []),
        pending_states=list(observation.pending_states or []),
        recovering_states=list(observation.recovering_states or []),
        happiness=observation.happiness,
        is_controlling=observation.is_controlling,
        observed_at=observation.observed_at,
        source=observation.source.value,
    )


async def presences_in_system(
    session: AsyncSession, system_address: int
) -> list[ResolvedPresence]:
    """Current presences in one system, most influential first (`UC-05` step 2)."""
    statement = _presence_rows(
        PresenceObservation.system_address == system_address
    )
    rows = [
        _to_resolved(observation, faction, system)
        for observation, faction, system in await session.execute(statement)
    ]
    # Influence descending, unknown influence last: a faction we have seen
    # but have no number for should not sort as if it had zero.
    return sorted(
        rows,
        key=lambda row: (row.influence is None, -(row.influence or 0.0), row.faction_name),
    )


async def presences_of_faction(
    session: AsyncSession, faction_id: int, *, monitored_only: set[int] | None = None
) -> list[ResolvedPresence]:
    """Every system where a faction is present (`FR-UI-03`, `UC-07`).

    Restricted to the caller's monitored systems when a set is given —
    `FR-UI-03` says "every monitored system where the faction is present",
    and a faction page that listed systems the squadron does not watch would
    be showing data it has no business collecting.
    """
    statement = _presence_rows(PresenceObservation.faction_id == faction_id)
    rows = [
        _to_resolved(observation, faction, system)
        for observation, faction, system in await session.execute(statement)
        if monitored_only is None or observation.system_address in monitored_only
    ]
    return sorted(
        rows,
        key=lambda row: (row.influence is None, -(row.influence or 0.0), row.system_address),
    )


async def monitored_system_addresses(
    session: AsyncSession, squadron_id: int | None = None
) -> set[int]:
    """Systems the caller may look at.

    With a squadron, that squadron's list; without, the union across every
    live squadron — which is what an admin sees and what the ingest filter
    uses (`FR-MON-05`).
    """
    statement = (
        select(MonitoredSystem.system_address)
        .join(Squadron, Squadron.id == MonitoredSystem.squadron_id)
        .where(MonitoredSystem.removed_at.is_(None), Squadron.deleted_at.is_(None))
    )
    if squadron_id is not None:
        statement = statement.where(MonitoredSystem.squadron_id == squadron_id)
    return {int(row[0]) for row in await session.execute(statement.distinct())}


async def load_system(session: AsyncSession, system_address: int) -> StarSystem | None:
    return await session.get(StarSystem, system_address)


async def load_faction(session: AsyncSession, faction_id: int) -> Faction | None:
    return await session.get(Faction, faction_id)


async def stations_in_system(
    session: AsyncSession, system_address: int, *, include_carriers: bool = False
) -> list[Station]:
    """Stations in a system. Carriers are excluded by default (`FR-MKT-03`)."""
    statement = select(Station).where(Station.system_address == system_address)
    if not include_carriers:
        statement = statement.where(Station.is_carrier.is_(False))
    return list(
        (await session.execute(statement.order_by(Station.distance_ls.nulls_last())))
        .scalars()
        .all()
    )


@dataclass(frozen=True, slots=True)
class SystemSummary:
    """One row of the monitored systems table (`FR-UI-02`, `UC-06`)."""

    system_address: int
    name: str | None
    priority: int | None
    note: str | None
    home_faction_influence: float | None
    home_faction_state: str | None
    home_faction_rank: int | None
    faction_count: int
    controlling_faction: str | None
    last_observed_at: datetime | None
    observation_count: int

    @property
    def age_seconds(self) -> float | None:
        if self.last_observed_at is None:
            return None
        return (datetime.now(UTC) - self.last_observed_at).total_seconds()


async def monitored_systems_for(
    session: AsyncSession, squadron_id: int, home_faction_id: int | None
) -> list[SystemSummary]:
    """The monitored systems table for one squadron.

    Home-faction influence and rank are computed here rather than in the
    template because "sorts by home-faction influence" (06-PLAN.md Phase 3)
    needs them as values, and a template cannot sort by something it works
    out while rendering.
    """
    monitored = (
        select(
            MonitoredSystem.system_address,
            MonitoredSystem.priority,
            MonitoredSystem.note,
        )
        .where(
            MonitoredSystem.squadron_id == squadron_id,
            MonitoredSystem.removed_at.is_(None),
        )
    )
    rows = list(await session.execute(monitored))
    if not rows:
        return []

    addresses = [int(row[0]) for row in rows]
    names = dict(
        (int(address), name)
        for address, name in await session.execute(
            select(StarSystem.system_address, StarSystem.name).where(
                StarSystem.system_address.in_(addresses)
            )
        )
    )

    counts = dict(
        (int(address), int(count))
        for address, count in await session.execute(
            select(
                PresenceObservation.system_address, func.count(PresenceObservation.id)
            )
            .where(PresenceObservation.system_address.in_(addresses))
            .group_by(PresenceObservation.system_address)
        )
    )

    by_system: dict[int, list[ResolvedPresence]] = {}
    statement = _presence_rows(
        PresenceObservation.system_address.in_(addresses)
    )
    for observation, faction, system in await session.execute(statement):
        by_system.setdefault(observation.system_address, []).append(
            _to_resolved(observation, faction, system)
        )

    summaries: list[SystemSummary] = []
    for address, priority, note in rows:
        address = int(address)
        presences = sorted(
            by_system.get(address, []),
            key=lambda row: (row.influence is None, -(row.influence or 0.0)),
        )
        home = next(
            (row for row in presences if row.faction_id == home_faction_id), None
        )
        controlling = next((row for row in presences if row.is_controlling), None)
        summaries.append(
            SystemSummary(
                system_address=address,
                name=names.get(address),
                priority=priority,
                note=note,
                home_faction_influence=home.influence if home else None,
                home_faction_state=home.state if home else None,
                home_faction_rank=(presences.index(home) + 1) if home else None,
                faction_count=len(presences),
                controlling_faction=controlling.faction_name if controlling else None,
                last_observed_at=max(
                    (row.observed_at for row in presences), default=None
                ),
                observation_count=counts.get(address, 0),
            )
        )
    return summaries
