"""System, monitored-systems and faction pages.

Implements FR-UI-01/02/03/04/05/08 and `UC-05`/`UC-06`/`UC-07`. 05-API.md
routes: `GET /systems`, `GET /systems/{system_address}`,
`GET /factions/{faction_id}`.

Squadron context follows 05-API.md "Auth": `?squadron=<slug>`, falling back
to the caller's first squadron. A slug the caller has no membership in is a
`404`, never a `403`, and a *system* the caller's squadrons do not monitor
is likewise not found — otherwise the page would confirm the existence of
data the squadron has no business seeing (`FR-TEN-02`).

`OQ-03` is assumed answered as recorded: a removed system is hidden from the
list and still reachable by direct link, so history survives the removal
(`FR-MON-03`).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.api.html.attribution_queries import conflicts_for_system
from edbgs.api.html.templating import render_page
from edbgs.auth.dependencies import (
    CurrentPrincipal,
    DbSession,
    OptionalSession,
    SettingsDep,
    squadron_context,
)
from edbgs.auth.errors import not_found
from edbgs.auth.principal import Principal, SquadronMembership
from edbgs.bgs import presence as bgs
from edbgs.models.galaxy import MonitoredSystem
from edbgs.models.tenancy import Squadron, SquadronFaction
from edbgs.views.bgs import (
    FactionPageView,
    FactionRelation,
    FactionSystemRow,
    MonitoredSystemRow,
    PresenceView,
    StationView,
    SystemHeaderView,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _resolve_squadron(principal: Principal, slug: str | None) -> SquadronMembership:
    """The squadron this page is about (05-API.md "Squadron context")."""
    if slug:
        return squadron_context(slug, principal)
    if not principal.memberships:
        raise not_found("You are not a member of any squadron.")
    return principal.memberships[0]


async def _relations(
    session: AsyncSession, squadron: Squadron
) -> tuple[int | None, dict[int, FactionRelation]]:
    """The squadron's home faction and its declared relations (`FR-TEN-03`)."""
    rows = await session.execute(
        select(SquadronFaction.faction_id, SquadronFaction.relation).where(
            SquadronFaction.squadron_id == squadron.id
        )
    )
    relations: dict[int, FactionRelation] = {
        int(faction_id): relation.value for faction_id, relation in rows
    }
    home_id = squadron.home_faction_id
    if home_id is not None:
        relations[home_id] = "home"
    return home_id, relations


@router.get("/systems", response_class=HTMLResponse)
async def systems_page(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
    sort: str = "influence",
) -> HTMLResponse:
    """The monitored systems table (`FR-UI-02`, `UC-06`).

    Sorting happens here, over resolved values, because the columns worth
    sorting by — home-faction influence and data age — are computed rather
    than stored (06-PLAN.md Phase 3: "sorts by home-faction influence and by
    data age").
    """
    entry = _resolve_squadron(principal, squadron)
    home_id, _relation_map = await _relations(db, entry.squadron)

    summaries = await bgs.monitored_systems_for(db, entry.squadron.id, home_id)
    rows = [MonitoredSystemRow.from_summary(summary) for summary in summaries]

    sorters = {
        # Unknown influence sorts last rather than as zero.
        "influence": lambda row: (row.home_influence is None, -(row.home_influence or 0.0)),
        "age": lambda row: (row.age_seconds is None, -(row.age_seconds or 0.0)),
        "name": lambda row: (row.display_name.lower(),),
        "priority": lambda row: (row.priority is None, row.priority or 0),
    }
    rows.sort(key=sorters.get(sort, sorters["influence"]))

    return render_page(
        request,
        "systems.html",
        settings,
        title=f"{entry.squadron.name} — monitored systems",
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_name=entry.squadron.name,
        squadron_slug=entry.squadron.slug,
        has_home_faction=home_id is not None,
        rows=rows,
        sort=sort,
    )


@router.get("/systems/{system_address}", response_class=HTMLResponse)
async def system_page(
    request: Request,
    system_address: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
    include_carriers: bool = False,
) -> HTMLResponse:
    """One system: header, factions, stations (`FR-UI-01`, `UC-05`)."""
    entry = _resolve_squadron(principal, squadron)
    home_id, relations = await _relations(db, entry.squadron)

    visible = await bgs.monitored_system_addresses(
        db, None if principal.is_global_admin else entry.squadron.id
    )
    if system_address not in visible:
        # Includes a system this squadron once monitored and has since
        # removed: `OQ-03` keeps those reachable by direct link, so the
        # check is against every row rather than only the live ones.
        removed = await db.get(MonitoredSystem, (entry.squadron.id, system_address))
        if removed is None and not principal.is_global_admin:
            raise not_found("No such monitored system.")

    system = await bgs.load_system(db, system_address)
    if system is None:
        raise not_found("Nothing is known about that system yet.")

    presences = await bgs.presences_in_system(db, system_address)
    stations = await bgs.stations_in_system(
        db, system_address, include_carriers=include_carriers
    )

    return render_page(
        request,
        "system.html",
        settings,
        title=system.name,
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        system=SystemHeaderView.from_row(
            system, is_monitored=system_address in visible
        ),
        presences=[
            PresenceView.from_resolved(
                item, relation=relations.get(item.faction_id, "neutral")
            )
            for item in presences
        ],
        stations=[StationView.from_row(station) for station in stations],
        # `FR-BGS-02`, and 05-API.md's system row: "header, current
        # presences, stations, conflicts". Resolved conflicts are included
        # because a war that ended last week is exactly what an officer
        # opening the page wants to see.
        conflicts=await conflicts_for_system(db, system_address),
        include_carriers=include_carriers,
        has_home_faction=home_id is not None,
    )


@router.get("/factions/{faction_id}", response_class=HTMLResponse)
async def faction_page(
    request: Request,
    faction_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
) -> HTMLResponse:
    """A faction across the squadron's monitored systems (`FR-UI-03`, `UC-07`)."""
    entry = _resolve_squadron(principal, squadron)
    _home_id, relations = await _relations(db, entry.squadron)

    faction = await bgs.load_faction(db, faction_id)
    if faction is None:
        raise not_found("No such faction.")

    visible = await bgs.monitored_system_addresses(
        db, None if principal.is_global_admin else entry.squadron.id
    )
    presences = await bgs.presences_of_faction(db, faction_id, monitored_only=visible)

    # Rank within each system, which is the column `FR-UI-03` asks for and
    # cannot be read off a single faction's row.
    rows: list[FactionSystemRow] = []
    for item in presences:
        in_system = await bgs.presences_in_system(db, item.system_address)
        rank = next(
            (
                index + 1
                for index, other in enumerate(in_system)
                if other.faction_id == faction_id
            ),
            None,
        )
        rows.append(
            FactionSystemRow(
                system_address=item.system_address,
                system_name=item.system_name,
                influence=item.influence,
                rank=rank,
                state=item.state,
                is_controlling=item.is_controlling,
                age_seconds=item.age_seconds,
                source=item.source,
            )
        )

    return render_page(
        request,
        "faction.html",
        settings,
        title=faction.name,
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        faction=FactionPageView.from_rows(
            faction, rows, relation=relations.get(faction_id, "neutral")
        ),
    )


@router.get("/factions", response_class=HTMLResponse)
async def factions_index(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
) -> HTMLResponse:
    """Factions present in the squadron's monitored systems.

    Not in 05-API.md's route table, which reaches a faction page from a
    system page or a search. Both of those are how you find a faction you
    already know about; this is how you find out which ones there are, and
    without it the faction page is unreachable until Phase 3's search exists.
    """
    entry = _resolve_squadron(principal, squadron)
    _home_id, relations = await _relations(db, entry.squadron)
    visible = await bgs.monitored_system_addresses(
        db, None if principal.is_global_admin else entry.squadron.id
    )

    seen: dict[int, tuple[str, int, int]] = {}
    for address in visible:
        for item in await bgs.presences_in_system(db, address):
            name, systems, controlled = seen.get(item.faction_id, (item.faction_name, 0, 0))
            seen[item.faction_id] = (
                name,
                systems + 1,
                controlled + (1 if item.is_controlling else 0),
            )

    factions = sorted(
        (
            {
                "faction_id": faction_id,
                "name": name,
                "systems": systems,
                "controlled": controlled,
                "relation": relations.get(faction_id, "neutral"),
            }
            for faction_id, (name, systems, controlled) in seen.items()
        ),
        key=lambda row: (-int(row["systems"]), str(row["name"]).lower()),
    )

    return render_page(
        request,
        "factions.html",
        settings,
        title="Factions",
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        factions=factions,
    )
