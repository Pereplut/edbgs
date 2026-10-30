"""Shared panel queries for the tick, system, review and API surfaces.

Implements the read side of `FR-ATR-07`, `FR-ATR-10`, `FR-BGS-02` and the
visibility rule `FR-TEN-05/06` — "every activity read passes through
`contribution_visibility`" — in **one** place, because three routes
assembling a panel three ways is how two of them end up subtly disagreeing
about what a cell contains.

Tenancy and visibility are applied here, in the query layer, never in a
template and never in a route (CLAUDE.md domain rule 7). A caller passes in
the system addresses it may see and the membership whose rank decides what
it may see *about* them; everything else follows from the query.

**Why this module imports `edbgs.views`.** The panels it returns are inert
Pydantic data, and two renderers consume them: Jinja, for the pages, and
`edbgs.api.v1`, which maps them into its own published schemas. Returning
the shape both need from one query is worth the upward import — the
alternative was a second derivation of the same cell for the JSON surface,
and a second derivation of `explained_score` is precisely the thing domain
rule 8 is there to stop drifting.
"""

from __future__ import annotations

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import permissions
from edbgs.auth.principal import SquadronMembership
from edbgs.bgs import attribution as attribution_queries
from edbgs.bgs import conflicts as conflict_queries
from edbgs.models.bgs import Activity, Attribution, Conflict
from edbgs.models.galaxy import Faction, StarSystem
from edbgs.models.identity import Cmdr
from edbgs.views.activity import ActivityPanel, ActivityTotal, to_row
from edbgs.views.attribution import (
    AttributionPanel,
    AttributionRow,
    ConflictDayRow,
    ConflictView,
)

__all__ = [
    "build_activity_panel",
    "conflicts_for_system",
    "panel_for_tick",
    "review_panel",
]


async def build_activity_panel(
    session: AsyncSession,
    *,
    entry: SquadronMembership,
    system_address: int | None = None,
    tick_id: int | None = None,
    faction_id: int | None = None,
    limit: int = 200,
) -> ActivityPanel:
    """The activity a viewer may see, in the shape their permissions allow.

    `FR-TEN-06`: `aggregate_only` yields totals per activity type and no
    names, for anybody; `officers` yields rows to officers and totals to
    pilots; `members` yields rows to everyone in the squadron.
    """
    visibility = entry.squadron.contribution_visibility
    can_see = permissions.can_view_contributions(entry.rank, visibility)

    # Conditions as a list, reused by both shapes: the two queries must
    # cover exactly the same rows, and building them from one filter is how
    # that stays true.
    conditions: list[ColumnElement[bool]] = []
    if system_address is not None:
        conditions.append(Activity.system_address == system_address)
    if tick_id is not None:
        conditions.append(Activity.tick_id == tick_id)
    if faction_id is not None:
        # Either side of the action: a bounty handed to our faction and a
        # crime committed against it are both "activity about this faction",
        # and a client asking about a faction wants both (05-API.md
        # `/systems/{system_address}/activity?faction`).
        conditions.append(
            or_(
                Activity.beneficiary_faction_id == faction_id,
                Activity.harmed_faction_id == faction_id,
            )
        )

    if not can_see:
        # Totals only. The CMDR columns are never selected, so there is
        # nothing for a template to leak.
        totals = await session.execute(
            select(
                Activity.activity_type,
                Activity.unit,
                func.sum(Activity.magnitude),
                func.count(Activity.id),
            )
            .where(*conditions)
            .group_by(Activity.activity_type, Activity.unit)
            .order_by(func.sum(Activity.magnitude).desc())
        )
        return ActivityPanel(
            visibility=visibility.value,
            can_see_cmdrs=False,
            totals=[
                ActivityTotal(
                    activity_type=activity_type.value,
                    unit=unit.value,
                    total=float(total or 0),
                    count=int(count),
                )
                for activity_type, unit, total, count in totals
            ],
        )

    beneficiary = select(Faction.id, Faction.name).subquery("beneficiary")
    harmed = select(Faction.id, Faction.name).subquery("harmed")
    statement = (
        select(Activity, Cmdr.name, beneficiary.c.name, harmed.c.name)
        .where(*conditions)
        .outerjoin(Cmdr, Cmdr.id == Activity.cmdr_id)
        .outerjoin(beneficiary, beneficiary.c.id == Activity.beneficiary_faction_id)
        .outerjoin(harmed, harmed.c.id == Activity.harmed_faction_id)
        .order_by(Activity.occurred_at.desc())
        .limit(limit)
    )
    rows = await session.execute(statement)
    return ActivityPanel(
        visibility=visibility.value,
        can_see_cmdrs=True,
        rows=[
            to_row(activity, cmdr_name=cmdr_name, beneficiary=good, harmed=bad)
            for activity, cmdr_name, good, bad in rows
        ],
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
