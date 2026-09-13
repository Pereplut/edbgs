"""Tick, activity and attribution routes.

Implements FR-UI-09 (tick view), the activity half of `UC-05` step 6 and
the attribution panel of `FR-ATR-07` — observed delta, contributing actions,
explained score and residual, per tick per system per faction.
05-API.md routes: `GET /ticks`, `GET /ticks/{id}`,
`GET /systems/{system_address}/activity`.

Every activity read passes through `contribution_visibility` (`FR-TEN-05/06`,
`AS-08`), decided in `edbgs.auth.permissions` and applied when the view
model is built — never in a template.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.api.html.attribution_queries import panel_for_tick
from edbgs.api.html.templating import render_page
from edbgs.auth import permissions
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
from edbgs.bgs import ticks as tick_queries
from edbgs.models.bgs import Activity, PresenceTick, Tick
from edbgs.models.galaxy import Faction, StarSystem
from edbgs.models.identity import Cmdr
from edbgs.views.activity import (
    ActivityPanel,
    ActivityTotal,
    TickPresenceRow,
    TickView,
    to_row,
)

logger = logging.getLogger(__name__)

router = APIRouter()


def _squadron(principal: Principal, slug: str | None) -> SquadronMembership:
    if slug:
        return squadron_context(slug, principal)
    if not principal.memberships:
        raise not_found("You are not a member of any squadron.")
    return principal.memberships[0]


async def build_activity_panel(
    session: AsyncSession,
    *,
    entry: SquadronMembership,
    system_address: int | None = None,
    tick_id: int | None = None,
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


@router.get("/ticks", response_class=HTMLResponse)
async def ticks_page(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
) -> HTMLResponse:
    """Detected ticks, newest first (`FR-UI-09`)."""
    entry = _squadron(principal, squadron)
    rows = await tick_queries.recent_ticks(db)
    gaps = await tick_queries.gaps_exceeding(db)

    return render_page(
        request,
        "ticks.html",
        settings,
        title="Ticks",
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        ticks=[TickView.from_row(tick) for tick in rows],
        gaps=[(start, end) for start, end in gaps],
    )


@router.get("/ticks/{tick_id}", response_class=HTMLResponse)
async def tick_page(
    request: Request,
    tick_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
) -> HTMLResponse:
    """What changed across the squadron's monitored systems in one tick."""
    entry = _squadron(principal, squadron)
    tick = await db.get(Tick, tick_id)
    if tick is None:
        raise not_found("No such tick.")

    visible = await bgs.monitored_system_addresses(
        db, None if principal.is_global_admin else entry.squadron.id
    )

    statement = (
        select(PresenceTick, Faction.name, StarSystem.name)
        .join(Faction, Faction.id == PresenceTick.faction_id)
        .outerjoin(
            StarSystem, StarSystem.system_address == PresenceTick.system_address
        )
        .where(PresenceTick.tick_id == tick_id)
        .order_by(StarSystem.name, PresenceTick.influence.desc())
    )
    by_system: dict[int, tuple[str | None, list[TickPresenceRow]]] = {}
    for row, faction_name, system_name in await db.execute(statement):
        if row.system_address not in visible:
            continue
        _name, rows = by_system.setdefault(row.system_address, (system_name, []))
        rows.append(
            TickPresenceRow(
                faction_id=row.faction_id,
                faction_name=faction_name,
                influence=row.influence,
                influence_delta=row.influence_delta,
                state=row.state,
                is_controlling=row.is_controlling,
                is_disputed=row.is_disputed,
                resolved_source=row.resolved_source.value if row.resolved_source else None,
            )
        )

    return render_page(
        request,
        "tick.html",
        settings,
        title=f"Tick #{tick_id}",
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        tick=TickView.from_row(tick),
        systems=[
            {"system_address": address, "name": name, "rows": rows}
            for address, (name, rows) in sorted(
                by_system.items(), key=lambda item: (item[1][0] or "")
            )
        ],
        activity=await build_activity_panel(db, entry=entry, tick_id=tick_id),
        # `FR-ATR-07`: observed delta, the contributing actions, the
        # explained score and the residual, for the systems this squadron
        # may see. Scoped by the same `visible` set as the presences above,
        # so tenancy is decided once (CLAUDE.md domain rule 7).
        attribution=await panel_for_tick(db, tick_id=tick_id, system_addresses=visible),
    )


@router.get("/systems/{system_address}/activity", response_class=HTMLResponse)
async def system_activity_page(
    request: Request,
    system_address: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
    squadron: str | None = None,
) -> HTMLResponse:
    """Squadron activity in one system, visibility-filtered (`UC-05` step 6)."""
    entry = _squadron(principal, squadron)
    visible = await bgs.monitored_system_addresses(
        db, None if principal.is_global_admin else entry.squadron.id
    )
    if system_address not in visible and not principal.is_global_admin:
        raise not_found("No such monitored system.")

    system = await bgs.load_system(db, system_address)
    return render_page(
        request,
        "system_activity.html",
        settings,
        title=f"{system.name if system else system_address} — activity",
        principal=principal,
        session=session,
        active_slug=entry.squadron.slug,
        squadron_slug=entry.squadron.slug,
        system_address=system_address,
        system_name=system.name if system else None,
        activity=await build_activity_panel(db, entry=entry, system_address=system_address),
    )
