"""The squadron's monitoring list.

Implements FR-MON-03/04/05 and the officer half of `UC-04`, and it is what
gives Phase 2's monitoring filter (Stage 5) something to filter on: with no
monitored systems, every non-position event is discarded and ingestion
stores nothing.

From Phase 3 a system may be added **by name**, resolved against EDSM
before it is accepted (`FR-MON-01`) and backfilled afterwards
(`FR-MON-02`). An ambiguous name yields the candidate list `UC-04` 2a asks
for, with coordinates and population, rather than a guess. Adding by
`SystemAddress` stays available and skips resolution — the address is the
identity (`D-03`), so there is nothing to resolve.

EDSM being slow or down never blocks the add: the system is monitored
either way and the backfill is queued separately, because refusing to watch
a system because a third-party service is unavailable would be the wrong
trade.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.api.html._responses import redirect
from edbgs.api.html.flash import error, success
from edbgs.api.html.templating import render_page
from edbgs.auth import audit, permissions
from edbgs.auth.audit import AuditAction
from edbgs.auth.dependencies import (
    CsrfProtected,
    CurrentPrincipal,
    DbSession,
    EdsmDep,
    OptionalSession,
    SettingsDep,
    client_ip,
    squadron_context,
)
from edbgs.auth.errors import not_found
from edbgs.auth.principal import Principal, SquadronMembership
from edbgs.auth.service import now
from edbgs.auth.sessions import read_session
from edbgs.ingest.monitoring import invalidate_cache
from edbgs.models.galaxy import MonitoredSystem, PresenceObservation, StarSystem
from edbgs.settings import Settings
from edbgs.sources.backfill import resolve_and_record
from edbgs.sources.edsm import EdsmFailure
from edbgs.views.bgs import SystemCandidateView
from edbgs.views.ingest import MonitoredSystemView
from edbgs.worker.queue import QueueUnavailableError, enqueue_edsm_backfill

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/squadrons/{slug}/systems", response_class=HTMLResponse)
async def systems_page(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    session: OptionalSession,
) -> HTMLResponse:
    entry = squadron_context(slug, principal)

    statement = (
        select(
            MonitoredSystem.system_address,
            StarSystem.name,
            MonitoredSystem.priority,
            MonitoredSystem.note,
            MonitoredSystem.added_at,
            select(func.count())
            .select_from(PresenceObservation)
            .where(PresenceObservation.system_address == MonitoredSystem.system_address)
            .scalar_subquery(),
        )
        .outerjoin(
            StarSystem, StarSystem.system_address == MonitoredSystem.system_address
        )
        .where(
            MonitoredSystem.squadron_id == entry.squadron.id,
            MonitoredSystem.removed_at.is_(None),
        )
        .order_by(MonitoredSystem.priority.nulls_last(), MonitoredSystem.added_at)
    )
    rows = (await db.execute(statement)).all()

    return render_page(
        request,
        "squadron_systems.html",
        settings,
        title=f"{entry.squadron.name} — monitored systems",
        principal=principal,
        session=session,
        active_slug=slug,
        squadron_name=entry.squadron.name,
        squadron_slug=entry.squadron.slug,
        viewer_is_officer=permissions.can_manage_monitoring(entry.rank),
        systems=[
            MonitoredSystemView(
                system_address=row[0],
                name=row[1],
                priority=row[2],
                note=row[3],
                added_at=row[4],
                presence_observations=row[5],
            )
            for row in rows
        ],
    )


@router.post("/squadrons/{slug}/systems")
async def add_system(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
    edsm: EdsmDep,
    system: Annotated[str, Form()] = "",
    system_address: Annotated[str, Form()] = "",
    priority: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
) -> Response:
    """Add a system by name or address, and audit it (`UC-04` step 6).

    A name goes to EDSM first (`FR-MON-01`). Exactly one match is added
    straight away; several render the disambiguation step (`UC-04` 2a); none,
    or an EDSM failure, is reported rather than guessed at.
    """
    entry = squadron_context(slug, principal)
    if not permissions.can_manage_monitoring(entry.rank):
        raise not_found()

    typed = (system_address or system).strip()
    if not typed:
        return redirect(
            f"/squadrons/{slug}/systems",
            settings,
            error("Enter a system name or address."),
        )

    if typed.isdigit():
        return await _monitor(
            request,
            db,
            settings,
            principal=principal,
            entry=entry,
            address=int(typed),
            name=None,
            priority=priority,
            note=note,
        )

    candidates = await resolve_and_record(db, edsm, typed)
    if isinstance(candidates, EdsmFailure):
        return redirect(
            f"/squadrons/{slug}/systems",
            settings,
            error(
                f"EDSM could not be reached to check {typed!r}: {candidates.reason}. "
                f"You can still add the system by its SystemAddress."
            ),
        )
    if not candidates:
        return redirect(
            f"/squadrons/{slug}/systems",
            settings,
            error(f"EDSM knows no system called {typed!r}."),
        )
    if len(candidates) == 1:
        only = candidates[0]
        return await _monitor(
            request,
            db,
            settings,
            principal=principal,
            entry=entry,
            address=only.system_address,
            name=only.name,
            priority=priority,
            note=note,
        )

    # `UC-04` 2a: an ambiguous name yields candidates with coordinates and
    # population, so the officer picks rather than the server guessing.
    return render_page(
        request,
        "squadron_systems_choose.html",
        settings,
        title=f"{entry.squadron.name} - which system?",
        principal=principal,
        session=read_session(request, settings),
        active_slug=slug,
        squadron_slug=slug,
        squadron_name=entry.squadron.name,
        typed=typed,
        priority=priority,
        note=note,
        candidates=[
            SystemCandidateView(
                system_address=candidate.system_address,
                name=candidate.name,
                coordinates=candidate.coordinates,
                population=candidate.population,
                allegiance=candidate.allegiance,
                controlling_faction=candidate.controlling_faction,
            )
            for candidate in candidates
        ],
    )


async def _monitor(
    request: Request,
    db: AsyncSession,
    settings: Settings,
    *,
    principal: Principal,
    entry: SquadronMembership,
    address: int,
    name: str | None,
    priority: str,
    note: str,
) -> RedirectResponse:
    """Record the monitoring row, audit it, and queue the EDSM backfill."""
    slug = entry.squadron.slug
    existing = await db.get(MonitoredSystem, (entry.squadron.id, address))
    if existing is not None and existing.removed_at is None:
        # `UC-04` 3a: already monitored is a no-op with a message.
        return redirect(
            f"/squadrons/{slug}/systems",
            settings,
            success("That system is already monitored by this squadron."),
        )

    if existing is not None:
        existing.removed_at = None
        existing.added_by = principal.user.id
        existing.added_at = now()
    else:
        db.add(
            MonitoredSystem(
                squadron_id=entry.squadron.id,
                system_address=address,
                added_by=principal.user.id,
                priority=int(priority) if priority.strip().isdigit() else None,
                note=note.strip() or None,
            )
        )

    audit.record(
        db,
        action=AuditAction.monitored_system_added,
        target_type="monitored_system",
        target_id=str(address),
        actor_user_id=principal.user.id,
        squadron_id=entry.squadron.id,
        after={"system_address": address, "name": name},
        ip=client_ip(request),
    )
    await invalidate_cache(None)

    label = name or str(address)
    try:
        await db.flush()
        await enqueue_edsm_backfill(settings, system_address=address, system_name=name)
    except QueueUnavailableError as exc:
        # The system is monitored either way; only the head start is lost.
        logger.warning(
            "monitoring.backfill_not_queued",
            extra={"system_address": address, "reason": str(exc)},
        )
        return redirect(
            f"/squadrons/{slug}/systems",
            settings,
            success(
                f"{label} is now monitored, but the EDSM backfill could not be "
                f"queued. It will fill in from journals, or re-add it later to "
                f"retry."
            ),
        )

    return redirect(
        f"/squadrons/{slug}/systems",
        settings,
        success(
            f"{label} is now monitored. EDSM data is being fetched; journals "
            f"uploaded from here on will store its activity."
        ),
    )


@router.post("/squadrons/{slug}/systems/{system_address}/remove")
async def remove_system(
    request: Request,
    slug: str,
    system_address: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentPrincipal,
    _csrf: CsrfProtected,
) -> RedirectResponse:
    """Stop ingesting a system. History is retained (`FR-MON-03`)."""
    entry = squadron_context(slug, principal)
    if not permissions.can_manage_monitoring(entry.rank):
        raise not_found()

    monitored = await db.get(MonitoredSystem, (entry.squadron.id, system_address))
    if monitored is None or monitored.removed_at is not None:
        return redirect(
            f"/squadrons/{slug}/systems", settings, error("That system is not monitored.")
        )

    monitored.removed_at = now()
    audit.record(
        db,
        action=AuditAction.monitored_system_removed,
        target_type="monitored_system",
        target_id=str(system_address),
        actor_user_id=principal.user.id,
        squadron_id=entry.squadron.id,
        before={"removed_at": None},
        after={"removed_at": monitored.removed_at.isoformat()},
        ip=client_ip(request),
    )
    await invalidate_cache(None)
    return redirect(
        f"/squadrons/{slug}/systems",
        settings,
        success(
            "Monitoring stopped. Everything already collected for that system "
            "is kept."
        ),
    )
