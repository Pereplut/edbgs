"""Global administration pages.

Implements the admin-only rows of the matrix in 01-REQUIREMENTS.md and
`UC-13` steps 1-2: review the audit log across squadrons, and disable a user
account globally. 05-API.md routes: `GET /admin/users`, `GET /admin/audit`.

From Phase 2 it also carries the invalidation action (`FR-ING-16`,
`UC-13`): an admin invalidates a `journal_file` with a reason, its derived
rows are removed, and the file record survives as the account of what was
taken out and why. That is the only supported way to remove bad data
(`D-15`, CLAUDE.md domain rule 12) — nothing here edits a derived row.

Reprocessing, raw-event purges and the ops panel (`GET /admin/ops`) act on
machinery that does not exist until Phase 9, and are not stubbed here — an
empty page that looks operational is worse than an absent one.

Every route depends on `CurrentAdmin`, which answers 404 rather than 403 to
a non-admin: an admin surface is not something a pilot should learn exists.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from edbgs.api.html._responses import redirect
from edbgs.api.html.flash import error, success
from edbgs.api.html.templating import render_page
from edbgs.auth import audit, queries, service
from edbgs.auth.audit import AuditAction
from edbgs.auth.dependencies import (
    CsrfProtected,
    CurrentAdmin,
    DbSession,
    OptionalSession,
    SettingsDep,
    client_ip,
)
from edbgs.auth.errors import ServiceError
from edbgs.ingest import reprocess
from edbgs.ingest.derive import PARSER_VERSION
from edbgs.ingest.invalidation import invalidate_journal_file
from edbgs.ingest.retention import current_boundary
from edbgs.models.identity import Cmdr
from edbgs.models.ingest import JournalFile
from edbgs.views.identity import AdminUserView, AuditEntryView
from edbgs.views.ingest import JournalFileView, ReprocessPeriodView

router = APIRouter(prefix="/admin")


@router.get("/users", response_class=HTMLResponse)
async def users_page(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    session: OptionalSession,
) -> HTMLResponse:
    users = await queries.list_all_users(db)
    return render_page(
        request,
        "admin_users.html",
        settings,
        title="Users",
        principal=principal,
        session=session,
        users=[AdminUserView.from_row(user) for user in users],
    )


@router.post("/users/{user_id}/active")
async def set_user_active(
    request: Request,
    user_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    _csrf: CsrfProtected,
    active: Annotated[str, Form()] = "false",
) -> RedirectResponse:
    """Enable or disable an account globally (`UC-13` step 2)."""
    should_activate = active.lower() in {"true", "1", "on", "yes"}
    try:
        target = await service.set_user_active(
            db,
            principal=principal,
            target_user_id=user_id,
            active=should_activate,
            ip=client_ip(request),
        )
    except ServiceError as exc:
        return redirect("/admin/users", settings, error(exc.message))

    return redirect(
        "/admin/users",
        settings,
        success(
            f"{target.email} enabled."
            if should_activate
            else f"{target.email} disabled; their sessions have been ended."
        ),
    )


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    session: OptionalSession,
) -> HTMLResponse:
    """The audit log across every squadron (`FR-AUTH-09`, admin row)."""
    entries = await queries.list_audit_entries(db, principal)
    return render_page(
        request,
        "audit.html",
        settings,
        title="Audit log",
        principal=principal,
        session=session,
        squadron=None,
        entries=[AuditEntryView.from_row(entry) for entry in entries],
        scope_label="all squadrons",
    )


@router.get("/journals", response_class=HTMLResponse)
async def journals_page(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    session: OptionalSession,
) -> HTMLResponse:
    """Recently ingested files, with the invalidation control (`FR-ING-16`)."""
    statement = (
        select(JournalFile, Cmdr)
        .outerjoin(Cmdr, Cmdr.id == JournalFile.cmdr_id)
        .order_by(JournalFile.uploaded_at.desc())
        .limit(200)
    )
    rows = (await db.execute(statement)).all()

    return render_page(
        request,
        "admin_journals.html",
        settings,
        title="Journal files",
        principal=principal,
        session=session,
        files=[JournalFileView.from_row(journal_file, cmdr) for journal_file, cmdr in rows],
    )


@router.post("/journals/{journal_file_id}/invalidate")
async def invalidate_journal(
    request: Request,
    journal_file_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    _csrf: CsrfProtected,
    reason: Annotated[str, Form()] = "",
) -> RedirectResponse:
    """Invalidate a file and remove what it derived.

    Re-uploading the same file afterwards does not resurrect the data: the
    raw events are marked invalid rather than deleted, so their dedup hashes
    still occupy the unique index and the re-upload stores nothing
    (`FR-ING-16`, `AS-14`).
    """
    journal_file = await db.get(JournalFile, journal_file_id)
    if journal_file is None:
        return redirect("/admin/journals", settings, error("No such file."))
    if journal_file.invalidated_at is not None:
        return redirect(
            "/admin/journals", settings, error("That file is already invalidated.")
        )

    try:
        outcome = await invalidate_journal_file(
            db,
            journal_file=journal_file,
            actor_user_id=principal.user.id,
            reason=reason,
        )
    except ValueError as exc:
        return redirect("/admin/journals", settings, error(str(exc)))

    audit.record(
        db,
        action=AuditAction.journal_file_invalidated,
        target_type="journal_file",
        target_id=str(journal_file_id),
        actor_user_id=principal.user.id,
        before={"invalidated_at": None},
        after={
            "reason": reason.strip(),
            "raw_events_invalidated": outcome.raw_events_invalidated,
            "presences_deleted": outcome.presences_deleted,
        },
        ip=client_ip(request),
    )
    return redirect(
        "/admin/journals",
        settings,
        success(
            f"Invalidated. {outcome.presences_deleted} derived presence rows "
            f"removed; {outcome.raw_events_invalidated} raw events marked invalid "
            f"and kept as the record of what was removed."
        ),
    )

@router.get("/reprocess", response_class=HTMLResponse)
async def reprocess_page(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    session: OptionalSession,
) -> HTMLResponse:
    """Periods holding raw events, and whether each can be rebuilt.

    A period behind the retention boundary is listed and marked rather than
    hidden: its derived rows are still the squadron's history, and the thing
    the operator needs to know is that a parser fix will not reach them
    (`FR-ING-12`, `FR-ING-14`).
    """
    found = await reprocess.periods(db)
    boundary = await current_boundary(db)

    return render_page(
        request,
        "admin_reprocess.html",
        settings,
        title="Reprocess",
        principal=principal,
        session=session,
        periods=[ReprocessPeriodView.from_period(period) for period in found],
        boundary=boundary,
        parser_version=PARSER_VERSION,
    )


@router.post("/reprocess/{slug}")
async def reprocess_period(
    request: Request,
    slug: str,
    settings: SettingsDep,
    db: DbSession,
    principal: CurrentAdmin,
    _csrf: CsrfProtected,
) -> RedirectResponse:
    """Rebuild one month's derived rows from its retained raw events."""
    try:
        month = datetime.strptime(slug, "%Y-%m").replace(tzinfo=UTC)
    except ValueError:
        return redirect("/admin/reprocess", settings, error("That is not a period."))

    outcome = await reprocess.reprocess_month(
        db, month=month, actor_user_id=principal.user.id
    )

    if not outcome.ran:
        # A refusal is the expected answer for a purged period, not a
        # failure: say why and change nothing.
        return redirect(
            "/admin/reprocess",
            settings,
            error(outcome.refused or "That period cannot be reprocessed."),
        )

    audit.record(
        db,
        action=AuditAction.period_reprocessed,
        target_type="period",
        target_id=slug,
        actor_user_id=principal.user.id,
        after={
            "raw_events_read": outcome.raw_events_read,
            "activities_rebuilt": outcome.activities_written,
            "presences_rebuilt": outcome.presences_written,
            "parser_version": outcome.parser_version,
        },
    )
    await db.commit()

    return redirect(
        "/admin/reprocess",
        settings,
        success(
            f"Rebuilt {outcome.month:%B %Y} from {outcome.raw_events_read} raw "
            f"events at parser version {outcome.parser_version}."
        ),
    )

