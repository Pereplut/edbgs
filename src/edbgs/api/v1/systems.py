"""Monitored systems, one system, its influence series and its activity.

Implements FR-API-01 over four rows of 05-API.md's read table:
`GET /systems`, `GET /systems/{system_address}`,
`GET /systems/{system_address}/influence` and
`GET /systems/{system_address}/activity`.

Every query here is scoped by `require_visible_system` or `visible_systems`
(`FR-TEN-02`, CLAUDE.md domain rule 7) and every one of them reuses the
same query layer the pages use — `edbgs.bgs.presence`, `edbgs.bgs.panels` —
rather than re-deriving a presence or an activity panel for JSON. A second
derivation of the same cell is how two surfaces come to disagree about what
a squadron did.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.api.v1.dependencies import (
    DbSession,
    ReadIdentity,
    ScopedSquadron,
    require_visible_system,
)
from edbgs.api.v1.pagination import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    clamp_limit,
    cursor_int,
    decode_cursor,
    encode_cursor,
)
from edbgs.auth.errors import not_found, validation_failed
from edbgs.bgs import conflicts as conflict_queries
from edbgs.bgs import panels
from edbgs.bgs import presence as bgs
from edbgs.bgs import ticks as tick_queries
from edbgs.models.bgs import PresenceTick, Tick
from edbgs.models.galaxy import Faction
from edbgs.schemas.api import Item, Meta, Page
from edbgs.schemas.api_bgs import (
    ActivityOut,
    ConflictOut,
    InfluencePointOut,
    MonitoredSystemOut,
    PresenceOut,
    StationOut,
    SystemDetailOut,
    SystemHeaderOut,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["systems"])

SystemSort = Literal["influence", "age", "name", "priority"]

LimitParam = Annotated[
    int | None,
    Query(ge=1, le=MAX_LIMIT, description=f"Page size, {MAX_LIMIT} max."),
]
CursorParam = Annotated[
    str | None, Query(description="`next_cursor` from the previous page.")
]


@router.get(
    "/systems",
    response_model=Page[MonitoredSystemOut],
    summary="Monitored systems for a squadron",
)
async def list_systems(
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    sort: Annotated[
        SystemSort, Query(description="influence, age, name or priority.")
    ] = "influence",
    state: Annotated[
        str | None,
        Query(description="Only systems whose home faction is in this state."),
    ] = None,
    conflict: Annotated[
        bool | None,
        Query(description="True for systems with an unresolved conflict only."),
    ] = None,
    stale_ticks: Annotated[
        int | None,
        Query(
            ge=1,
            description=(
                "Only systems with no observation since this many ticks ago. "
                "`FR-UI-05` treats more than two ticks as stale."
            ),
        ),
    ] = None,
    limit: LimitParam = None,
    cursor: CursorParam = None,
) -> Page[MonitoredSystemOut]:
    """The squadron's monitored systems, filtered and sorted (`FR-UI-02`'s data).

    **Why this one list pages by position.** Keyset paging needs the sort
    key in the database, and the two columns worth sorting by here —
    home-faction influence and data age — are computed per request from
    resolved observations (`bgs.monitored_systems_for`). The monitored set
    is bounded by design (`NFR-PERF-01`: 200 systems), so the whole list is
    resolved once and the cursor carries a position in it. Everywhere the
    sort key *is* stored, the cursor carries the key instead.
    """
    page_size = clamp_limit(limit)
    offset = cursor_int(decode_cursor(cursor), "offset") or 0
    if offset < 0:
        raise validation_failed("`cursor` is not a cursor this server issued.")

    home_id = entry.squadron.home_faction_id
    summaries = await bgs.monitored_systems_for(db, entry.squadron.id, home_id)

    if state is not None:
        # Matched case-insensitively against the display state, which is
        # what the journal writes and all a client has to hand: a faction
        # state has no symbol to key on in the game's own data, so this is
        # the one place a name comparison is the only option available
        # (domain rule 11 forbids keying on a `*_Localised` string, and a
        # `FactionState` is neither localised nor a key).
        wanted = state.strip().casefold()
        summaries = [
            row
            for row in summaries
            if (row.home_faction_state or "").casefold() == wanted
        ]

    if conflict is not None:
        open_conflicts = await conflict_queries.conflicts_in_systems(
            db,
            {row.system_address for row in summaries},
            include_resolved=False,
        )
        in_conflict = {row.system_address for row in open_conflicts}
        summaries = [
            row
            for row in summaries
            if (row.system_address in in_conflict) is conflict
        ]

    if stale_ticks is not None:
        boundary = await _tick_boundary(db, stale_ticks)
        if boundary is not None:
            # A system with no observation at all is stale by definition,
            # and is the case an officer most wants in this list.
            summaries = [
                row
                for row in summaries
                if row.last_observed_at is None or row.last_observed_at < boundary
            ]

    rows = [MonitoredSystemOut.from_summary(summary) for summary in summaries]

    sorters = {
        # Unknown influence sorts last rather than as zero — the same rule
        # the page uses, for the same reason.
        "influence": lambda row: (
            row.home_faction_influence is None,
            -(row.home_faction_influence or 0.0),
        ),
        "age": lambda row: (row.age_seconds is None, -(row.age_seconds or 0.0)),
        "name": lambda row: (row.name or f"System {row.system_address}").lower(),
        "priority": lambda row: (row.priority is None, row.priority or 0),
    }
    rows.sort(key=sorters[sort])

    window = rows[offset : offset + page_size]
    has_more = offset + page_size < len(rows)
    return Page(
        data=window,
        next_cursor=(
            encode_cursor({"offset": offset + page_size}) if has_more else None
        ),
        meta=Meta(squadron=entry.squadron.slug),
    )


async def _tick_boundary(db: AsyncSession, ticks_ago: int) -> datetime | None:
    """`window_start` of the tick `ticks_ago` ticks back, or None if too few.

    Staleness in ticks rather than in hours because a tick is the BGS's own
    unit (`FR-UI-05`), and tick windows are neither evenly spaced nor
    exactly daily — converting "two ticks" into "48 hours" would call a
    system stale on a day the game recalculated twice and fresh on a day it
    did not.
    """
    recent = await tick_queries.recent_ticks(db, limit=ticks_ago)
    if len(recent) < ticks_ago:
        return None
    return recent[-1].window_start


@router.get(
    "/systems/{system_address}",
    response_model=Item[SystemDetailOut],
    summary="One system: header, presences, stations, conflicts",
)
async def read_system(
    system_address: int,
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    include_carriers: Annotated[
        bool, Query(description="Include fleet carriers in `stations` (`FR-MKT-03`).")
    ] = False,
) -> Item[SystemDetailOut]:
    visible = await require_visible_system(db, identity, entry, system_address)

    system = await bgs.load_system(db, system_address)
    if system is None:
        raise not_found("Nothing is known about that system yet.")

    presences = await bgs.presences_in_system(db, system_address)
    stations = await bgs.stations_in_system(
        db, system_address, include_carriers=include_carriers
    )
    conflicts = await panels.conflicts_for_system(db, system_address)

    return Item(
        data=SystemDetailOut(
            system=SystemHeaderOut.from_row(
                system, is_monitored=system_address in visible
            ),
            presences=[PresenceOut.from_resolved(row) for row in presences],
            stations=[StationOut.from_row(station) for station in stations],
            conflicts=[ConflictOut.from_view(view) for view in conflicts],
        ),
        meta=Meta(squadron=entry.squadron.slug),
    )


@router.get(
    "/systems/{system_address}/influence",
    response_model=Page[InfluencePointOut],
    summary="Tick-bucketed influence series for charting",
)
async def read_influence(
    system_address: int,
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    from_: Annotated[
        datetime | None,
        Query(alias="from", description="Only ticks whose window ends at or after this."),
    ] = None,
    to: Annotated[
        datetime | None,
        Query(description="Only ticks whose window starts at or before this."),
    ] = None,
    faction: Annotated[
        int | None, Query(description="Restrict the series to one faction id.")
    ] = None,
    limit: LimitParam = None,
    cursor: CursorParam = None,
) -> Page[InfluencePointOut]:
    """One system's influence per tick, oldest first (`FR-BGS-01`'s data).

    Read from `presence_tick`, which is the resolved value per cell per tick
    — not from raw observations. A difference between two arbitrary
    observations is not a per-tick delta, and 06-PLAN.md Phase 3 is explicit
    that showing one under that name would be worse than omitting it.

    Oldest first, because this is a series to plot rather than a feed to
    scroll: a chart drawn from a reverse-ordered page has to sort it back.
    """
    await require_visible_system(db, identity, entry, system_address)
    page_size = clamp_limit(limit)
    after_tick = cursor_int(decode_cursor(cursor), "tick_id")

    if from_ is not None and to is not None and from_ > to:
        raise validation_failed("`from` is after `to`.")

    statement = (
        select(PresenceTick, Faction.name, Tick)
        .join(Tick, Tick.id == PresenceTick.tick_id)
        .join(Faction, Faction.id == PresenceTick.faction_id)
        .where(PresenceTick.system_address == system_address)
        .order_by(Tick.window_start, PresenceTick.faction_id)
        .limit(page_size)
    )
    if from_ is not None:
        statement = statement.where(Tick.window_end >= from_)
    if to is not None:
        statement = statement.where(Tick.window_start <= to)
    if faction is not None:
        statement = statement.where(PresenceTick.faction_id == faction)
    if after_tick is not None:
        statement = statement.where(PresenceTick.tick_id > after_tick)

    rows = list(await db.execute(statement))
    points = [
        InfluencePointOut(
            tick_id=row.tick_id,
            window_start=tick.window_start,
            window_end=tick.window_end,
            faction_id=row.faction_id,
            faction_name=faction_name,
            influence=row.influence,
            influence_delta=row.influence_delta,
            state=row.state,
            is_controlling=row.is_controlling,
            resolved_source=(
                row.resolved_source.value if row.resolved_source else None
            ),
        )
        for row, faction_name, tick in rows
    ]

    return Page(
        data=points,
        next_cursor=(
            encode_cursor({"tick_id": points[-1].tick_id})
            if len(points) == page_size and points
            else None
        ),
        meta=Meta(squadron=entry.squadron.slug),
    )


@router.get(
    "/systems/{system_address}/activity",
    response_model=Item[ActivityOut],
    summary="Squadron activity in one system, visibility-filtered",
)
async def read_activity(
    system_address: int,
    identity: ReadIdentity,
    entry: ScopedSquadron,
    db: DbSession,
    tick: Annotated[int | None, Query(description="Restrict to one tick id.")] = None,
    faction: Annotated[
        int | None,
        Query(description="Restrict to actions benefiting or harming one faction."),
    ] = None,
    limit: Annotated[
        int | None, Query(ge=1, le=MAX_LIMIT, description="Rows, when rows are shown.")
    ] = None,
) -> Item[ActivityOut]:
    """Activity in one system (`UC-05` step 6), through the visibility rule.

    `contribution_visibility` decides the *shape*: rows with commander names
    for a viewer allowed them, totals without names for one who is not
    (`FR-TEN-05/06`, `AS-08`). The decision is made in `edbgs.bgs.panels`,
    which the tick and system pages call too, so the JSON surface cannot
    disagree with the page about who may see a name.
    """
    await require_visible_system(db, identity, entry, system_address)

    panel = await panels.build_activity_panel(
        db,
        entry=entry,
        system_address=system_address,
        tick_id=tick,
        faction_id=faction,
        limit=clamp_limit(limit) if limit is not None else DEFAULT_LIMIT * 4,
    )
    return Item(
        data=ActivityOut.from_panel(panel), meta=Meta(squadron=entry.squadron.slug)
    )


__all__ = ["router"]
