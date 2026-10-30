"""Upload and job-status routes.

Implements FR-UI-06, FR-ING-01/02/04 and `UC-01`. 05-API.md routes:
`GET /upload`, `POST /upload`, `GET /jobs/{id}`.

This is the first genuinely asynchronous action in the product, so it is the
first place CLAUDE.md's rule applies: "Every async UI action has an explicit
loading state (HTMX `hx-indicator`) and a rendered error state. A spinner
that can never resolve is a bug." The job partial polls until the job
reaches a terminal state and then stops polling — including when the job
*failed*, which is what stops the spinner spinning forever.

Uploading requires an acknowledged privacy notice (`NFR-PRIV-04`), enforced
by the `PrivacyAcknowledged` dependency rather than by a check here.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from edbgs.api.html._responses import redirect
from edbgs.api.html.flash import error, success
from edbgs.api.html.templating import render_page, render_partial
from edbgs.auth.dependencies import (
    CsrfProtected,
    DbSession,
    OptionalSession,
    PrivacyAcknowledged,
    SettingsDep,
    client_ip,
)
from edbgs.auth.errors import not_found
from edbgs.ingest.upload import UploadedFile, accept_upload, load_job
from edbgs.views.ingest import IngestJobView
from edbgs.worker.queue import QueueUnavailableError, enqueue_upload

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/upload", response_class=HTMLResponse)
async def upload_form(
    request: Request,
    settings: SettingsDep,
    principal: PrivacyAcknowledged,
    session: OptionalSession,
) -> HTMLResponse:
    return render_page(
        request,
        "upload.html",
        settings,
        title="Upload journals",
        principal=principal,
        session=session,
        max_file_mb=settings.max_journal_file_bytes / 1_048_576,
        max_request_mb=settings.max_upload_request_bytes / 1_048_576,
        max_files=settings.max_upload_files,
    )


@router.post("/upload")
async def upload_submit(
    request: Request,
    settings: SettingsDep,
    db: DbSession,
    principal: PrivacyAcknowledged,
    _csrf: CsrfProtected,
    files: Annotated[list[UploadFile], File()],
    bind_unknown: Annotated[str | None, Form()] = None,
) -> RedirectResponse:
    """Validate a batch and enqueue it (`FR-ING-04`: returns a job id at once)."""
    if not files or all(not file.filename for file in files):
        return redirect("/upload", settings, error("Choose at least one file."))
    if len(files) > settings.max_upload_files:
        return redirect(
            "/upload",
            settings,
            error(f"At most {settings.max_upload_files} files per upload."),
        )

    uploaded: list[UploadedFile] = []
    total = 0
    for file in files:
        if not file.filename:
            continue
        data = await file.read()
        total += len(data)
        if total > settings.max_upload_request_bytes:
            limit_mb = settings.max_upload_request_bytes / 1_048_576
            return redirect(
                "/upload",
                settings,
                error(
                    f"That batch is over the {limit_mb:.0f} MB per-upload limit. "
                    f"Send it in smaller batches."
                ),
            )
        uploaded.append(UploadedFile(filename=file.filename, data=data))

    outcome = await accept_upload(
        db,
        user=principal.user,
        files=uploaded,
        settings=settings,
        bind_unknown=bind_unknown is not None,
        ip=client_ip(request),
    )

    if outcome.job_id is None:
        reasons = "; ".join(
            f"{result.filename}: {result.error}" for result in outcome.rejected
        )
        return redirect("/upload", settings, error(f"Nothing could be queued. {reasons}"))

    payload = [
        {"filename": file.filename, "data": file.data, "cmdr_id": file.cmdr_id}
        for file in outcome.accepted
    ]
    market_payload = [
        {"filename": market.filename, "data": market.data}
        for market in outcome.markets
    ]
    try:
        # Flush the job row before enqueuing: a worker can pick the task up
        # the instant it is queued, and it must find the row already there.
        await db.flush()
        await enqueue_upload(
            settings,
            job_id=outcome.job_id,
            files=payload,
            markets=market_payload,
        )
    except QueueUnavailableError:
        # The transaction is rolled back by the session scope, so no orphan
        # job row survives to be polled forever.
        raise

    logger.info(
        "upload.accepted",
        extra={
            "user_id": principal.user.id,
            "job_id": outcome.job_id,
            "accepted": len(outcome.accepted),
            "markets": len(outcome.markets),
            "rejected": len(outcome.rejected),
        },
    )
    message = f"{len(outcome.accepted) + len(outcome.markets)} file(s) queued."
    if outcome.rejected:
        message += f" {len(outcome.rejected)} refused — see the results below."
    return redirect(f"/jobs/{outcome.job_id}", settings, success(message))


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_page(
    request: Request,
    job_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: PrivacyAcknowledged,
    session: OptionalSession,
) -> HTMLResponse:
    job = await load_job(db, job_id, principal.user)
    if job is None:
        raise not_found("No such job.")
    return render_page(
        request,
        "job.html",
        settings,
        title=f"Upload #{job_id}",
        principal=principal,
        session=session,
        job=IngestJobView.from_row(job),
    )


@router.get("/jobs/{job_id}/status", response_class=HTMLResponse)
async def job_status_partial(
    request: Request,
    job_id: int,
    settings: SettingsDep,
    db: DbSession,
    principal: PrivacyAcknowledged,
) -> HTMLResponse:
    """The HTMX-polled fragment (`FR-ING-04`, 05-API.md `GET /jobs/{id}`).

    Stops polling once the job is finished — successfully or not — by
    rendering a fragment without the `hx-trigger` that drives the poll.
    """
    job = await load_job(db, job_id, principal.user)
    if job is None:
        raise not_found("No such job.")
    return render_partial(
        request, "partials/job_status.html", job=IngestJobView.from_row(job)
    )
