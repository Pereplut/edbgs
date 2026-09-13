"""Shared query helpers for the attribution panel and conflict views.

Kept out of the routers so the tick page, the system page and the officer
review list build the same view models from the same joins — three routes
assembling a panel three ways is how two of them end up subtly disagreeing
about what a cell contains.

Implements the read side of `FR-ATR-07`, `FR-ATR-10` and `FR-BGS-02`.
Tenancy is applied here, in the query layer, never in a template
(CLAUDE.md domain rule 7).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.bgs import attribution as attribution_queries
from edbgs.bgs import conflicts as conflict_queries
from edbgs.models.bgs import Attribution, Conflict
from edbgs.models.galaxy import Faction, StarSystem
from edbgs.views.attribution import (
    AttributionPanel,
    AttributionRow,
    ConflictDayRow,
    ConflictView,
)


async def _names(
    session: AsyncSession, *, faction_ids: set[int], system_addresses: set[int]
) -> tuple[dict[int, str], dict[int, str]]:
    """Faction and system display names for a set of ids, in two queries."""
    factions: dict[int, str] = {}
    if faction_ids:
        rows = await session.execute(
            select(Faction.id, Faction.name).where(Faction.id.in_(faction_ids))
        )
        factions = {int(faction_id): name for faction_id, name in rows}

    systems: dict[int, str] = {}
    if system_addresses:
        rows = await session.execute(
            select(StarSystem.system_address, StarSystem.name).where(
                StarSystem.system_address.in_(system_addresses)
            )
        )
        systems = {int(address): name for address, name in rows}
    return factions, systems


async def _to_panel(session: AsyncSession, rows: list[Attribution]) -> AttributionPanel:
    faction_names, system_names = await _names(
        session,
        faction_ids={row.faction_id for row in rows},
        system_addresses={row.system_address for row in rows},
    )
    return AttributionPanel(
        rows=[
            AttributionRow.from_row(
                row,
                faction_name=faction_names.get(row.faction_id, "Unknown faction"),
                system_name=system_names.get(row.system_address),
            )
            for row in rows
        ]
    )


async def panel_for_tick(
    session: AsyncSession, *, tick_id: int, system_addresses: set[int]
) -> AttributionPanel:
    """The attribution panel for one tick, scoped to visible systems."""
    rows = await attribution_queries.attribution_for_tick(
        session, tick_id, system_addresses=system_addresses
    )
    return await _to_panel(session, rows)


async def review_panel(
    session: AsyncSession, *, system_addresses: set[int]
) -> AttributionPanel:
    """Cells whose journal and EDDN values disagree (`FR-ATR-10`)."""
    rows = await attribution_queries.divergent_cells(
        session, system_addresses=system_addresses
    )
    return await _to_panel(session, rows)


async def _to_view(
    session: AsyncSession, conflict: Conflict, *, with_days: bool
) -> ConflictView:
    faction_names, system_names = await _names(
        session,
        faction_ids={
            conflict.faction_a_id,
            conflict.faction_b_id,
            *([conflict.winner_faction_id] if conflict.winner_faction_id else []),
        },
        system_addresses={conflict.system_address},
    )
    days = (
        await conflict_queries.days_for(session, conflict.id) if with_days else []
    )
    last = days[-1] if days else None
    return ConflictView(
        id=conflict.id,
        system_address=conflict.system_address,
        system_name=system_names.get(conflict.system_address),
        type=conflict.type.value,
        status=conflict.status.value,
        faction_a_name=faction_names.get(conflict.faction_a_id, "Unknown faction"),
        faction_b_name=faction_names.get(conflict.faction_b_id, "Unknown faction"),
        score_a=last.score_a if last else 0,
        score_b=last.score_b if last else 0,
        winner_faction_name=(
            faction_names.get(conflict.winner_faction_id)
            if conflict.winner_faction_id
            else None
        ),
        first_seen_at=conflict.first_seen_at,
        last_seen_at=conflict.last_seen_at,
        days=[ConflictDayRow.from_row(day) for day in days],
    )


async def conflicts_for_system(
    session: AsyncSession, system_address: int, *, include_resolved: bool = True
) -> list[ConflictView]:
    """Conflicts in one system, with their score lines (`FR-BGS-02`)."""
    rows = await conflict_queries.conflicts_in_systems(
        session, {system_address}, include_resolved=include_resolved
    )
    return [await _to_view(session, conflict, with_days=True) for conflict in rows]
