"""Ingest endpoints: files, plugin line batches, markets, job status.

Implements `FR-API-02` and the ingest half of 05-API.md:
`POST /ingest/journal`, `POST /ingest/journal-lines`, `POST /ingest/market`
and `GET /ingest/jobs/{id}`. Together with `edbgs.ingest.plugin` these are
what `UC-02` needs — "a session's events appear on the site within one batch
interval without any manual upload" (06-PLAN.md Phase 8).

Every route here:

- requires the `ingest` scope, so a `read` token cannot submit anything
  (`FR-API-03`) and an unacknowledged privacy notice blocks submission
  (`NFR-PRIV-04`) — both decided by the `IngestIdentity` dependency rather
  than re-checked here;
- validates and enqueues without parsing, because `web` never parses a
  journal inline (03-ARCHITECTURE.md "Processes");
- answers `202` with a `job_id`, because "accepted" is the honest claim at
  that point and the outcome is a poll away (`FR-ING-04`).

A job belongs to the user who submitted it, so another user's job is `404`
rather than `403` — the same rule as everywhere else (05-API.md "Auth").
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, File, Query, Request, Response, UploadFile, status

from edbgs.api.v1.dependencies import DbSession, IngestIdentity, SettingsDep
from edbgs.auth.dependencies import client_ip
from edbgs.auth.errors import file_too_large, not_found, unsupported_file, validation_failed
from edbgs.ingest.plugin import accept_batch
from edbgs.ingest.upload import UploadedFile, accept_upload, load_job
from edbgs.market.parser import looks_like_market_file
from edbgs.schemas.api import Item, Meta
from edbgs.schemas.api_ingest import (
    BatchAcceptedOut,
    IngestAcceptedOut,
    JobStatusOut,
    JournalLinesIn,
)
from edbgs.worker.queue import enqueue_upload

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ingest"])

ACCEPTED = status.HTTP_202_ACCEPTED


async def _read_files(
    files: list[UploadFile], settings: SettingsDep
) -> list[UploadedFile]:
    """Read an upload batch into memory, enforcing both caps (`FR-ING-01`).

    The per-request cap is checked as the bytes arrive rather than after,
    so an oversized batch is refused without first being held in full.
    """
    named = [file for file in files if file.filename]
    if not named:
        raise validation_failed("Send at least one file in `files`.")
    if len(named) > settings.max_upload_files:
        raise validation_failed(
            f"At most {settings.max_upload_files} files per request.",
            files=len(named),
            limit=settings.max_upload_files,
        )

    uploaded: list[UploadedFile] = []
    total = 0
    for file in named:
        data = await file.read()
        total += len(data)
        if total > settings.max_upload_request_bytes:
            raise file_too_large(
                f"That batch is over the "
                f"{settings.max_upload_request_bytes / 1_048_576:.0f} MB "
                f"per-request limit. Send it in smaller batches.",
                limit=settings.max_upload_request_bytes,
            )
        uploaded.append(UploadedFile(filename=str(file.filename), data=data))
    return uploaded


async def _queue(
    request: Request,
    db: DbSession,
    identity: IngestIdentity,
    settings: SettingsDep,
    uploaded: list[UploadedFile],
    *,
    bind_unknown: bool,
) -> IngestAcceptedOut:
    """Validate a batch, create its job and enqueue it.

    Shared by `/ingest/journal` and `/ingest/market` because the router's
    two file endpoints differ only in what they *expect*: the acceptance
    logic routes each file by its own content (`event == "Market"` and an
    `Items[]` array), exactly as the upload form does, so a `Market.json`
    posted to the journal endpoint still lands correctly rather than being
    refused on a technicality.
    """
    outcome = await accept_upload(
        db,
        user=identity.principal.user,
        files=uploaded,
        settings=settings,
        bind_unknown=bind_unknown,
        ip=client_ip(request),
    )

    if outcome.job_id is None:
        return IngestAcceptedOut(
            job_id=None,
            queued=[],
            rejected=[
                {"filename": result.filename, "error": result.error}
                for result in outcome.rejected
            ],
        )

    await db.flush()
    await enqueue_upload(
        settings,
        job_id=outcome.job_id,
        files=[
            {"filename": file.filename, "data": file.data, "cmdr_id": file.cmdr_id}
            for file in outcome.accepted
        ],
        markets=[
            {"filename": market.filename, "data": market.data}
            for market in outcome.markets
        ],
    )

    logger.info(
        "api.ingest_accepted",
        extra={
            "user_id": identity.principal.user.id,
            "job_id": outcome.job_id,
            "accepted": len(outcome.accepted),
            "markets": len(outcome.markets),
            "rejected": len(outcome.rejected),
        },
    )
    return IngestAcceptedOut(
        job_id=outcome.job_id,
        queued=[
            *(file.filename for file in outcome.accepted),
            *(market.filename for market in outcome.markets),
        ],
        rejected=[
            {"filename": result.filename, "error": result.error}
            for result in outcome.rejected
        ],
    )


@router.post(
    "/ingest/journal",
    status_code=ACCEPTED,
    response_model=Item[IngestAcceptedOut],
    summary="Submit journal files for ingestion",
)
async def ingest_journal(
    request: Request,
    identity: IngestIdentity,
    db: DbSession,
    settings: SettingsDep,
    files: Annotated[list[UploadFile], File(description="Repeated `files` parts.")],
    bind_unknown: Annotated[
        bool,
        Query(
            description=(
                "Bind an unrecognised commander to this account, as the "
                "upload form's checkbox does (`UC-01` 3a). Off by default: a "
                "machine client claiming a commander silently is exactly "
                "what `FR-AUTH-06` guards against."
            )
        ),
    ] = False,
) -> Item[IngestAcceptedOut]:
    uploaded = await _read_files(files, settings)
    return Item(
        data=await _queue(
            request, db, identity, settings, uploaded, bind_unknown=bind_unknown
        ),
        meta=Meta(),
    )


@router.post(
    "/ingest/journal-lines",
    status_code=ACCEPTED,
    response_model=Item[BatchAcceptedOut],
    summary="Submit a batch of journal lines from the EDMC plugin",
)
async def ingest_journal_lines(
    request: Request,
    identity: IngestIdentity,
    db: DbSession,
    settings: SettingsDep,
    body: JournalLinesIn,
) -> Item[BatchAcceptedOut]:
    """`UC-02` step 2. Idempotent: a retried batch stores nothing new.

    A batch whose exact bytes we already hold is reported as duplicate and
    not re-queued (`D-32`); a batch that overlaps an earlier one only
    partly is queued and deduplicated per event by the pipeline
    (`FR-ING-08`). Either way the plugin may drop it from its spool on a
    `202`, which is what makes "killing the server mid-session loses
    nothing" true (06-PLAN.md Phase 8).
    """
    outcome = await accept_batch(
        db,
        user=identity.principal.user,
        fid=body.fid,
        cmdr_name=body.cmdr,
        lines=list(body.lines),
        settings=settings,
        ip=client_ip(request),
    )

    if outcome.job_id is not None and outcome.accepted:
        await db.flush()
        await enqueue_upload(
            settings,
            job_id=outcome.job_id,
            files=[
                {
                    "filename": outcome.filename,
                    "data": outcome.data,
                    "cmdr_id": outcome.cmdr_id,
                    "source": "plugin",
                }
            ],
        )
        logger.info(
            "api.batch_accepted",
            extra={
                "user_id": identity.principal.user.id,
                "job_id": outcome.job_id,
                "lines": outcome.accepted,
            },
        )

    return Item(
        data=BatchAcceptedOut(
            job_id=outcome.job_id,
            accepted=outcome.accepted,
            duplicates=outcome.duplicates,
        ),
        meta=Meta(),
    )


@router.post(
    "/ingest/market",
    status_code=ACCEPTED,
    response_model=Item[IngestAcceptedOut],
    summary="Submit a Market.json snapshot",
)
async def ingest_market(
    request: Request,
    identity: IngestIdentity,
    db: DbSession,
    settings: SettingsDep,
    response: Response,
    files: Annotated[
        list[UploadFile] | None,
        File(description="Repeated `files` parts, as multipart."),
    ] = None,
) -> Item[IngestAcceptedOut]:
    """05-API.md: "`Market.json` body or multipart".

    A raw body is accepted because that is what a client holding the file
    has: EDMC reads `Market.json` and has no reason to build a multipart
    envelope around it. The body is checked to actually be a market file
    before it is queued — posting a journal here is a `415` rather than a
    silent reclassification, since a client that confused the two endpoints
    has a bug worth hearing about.
    """
    if files:
        uploaded = await _read_files(files, settings)
    else:
        data = await request.body()
        if not data:
            raise validation_failed(
                "Send the `Market.json` as the request body, or as a "
                "multipart `files` part."
            )
        if len(data) > settings.max_journal_file_bytes:
            raise file_too_large(
                f"That file is over the "
                f"{settings.max_journal_file_bytes / 1_048_576:.0f} MB limit.",
                size=len(data),
                limit=settings.max_journal_file_bytes,
            )
        if not looks_like_market_file("Market.json", data):
            raise unsupported_file(
                "That body is not a `Market.json` — it has no `Market` event "
                "with an `Items` array. Journals go to `/ingest/journal`."
            )
        uploaded = [UploadedFile(filename="Market.json", data=data)]

    return Item(
        data=await _queue(
            request, db, identity, settings, uploaded, bind_unknown=False
        ),
        meta=Meta(),
    )


@router.get(
    "/ingest/jobs/{job_id}",
    response_model=Item[JobStatusOut],
    summary="Status and per-file results of one ingest job",
)
async def read_job(
    job_id: int,
    identity: IngestIdentity,
    db: DbSession,
) -> Item[JobStatusOut]:
    """`FR-ING-04`: per-file progress and per-file results.

    Requires the `ingest` scope rather than `read`: the client that needs
    this is the one that submitted the work, and the plugin holds an
    `ingest` token only. A job is not squadron-scoped data — it is the
    caller's own submission — so the scope that created it is the scope
    that can read it.
    """
    job = await load_job(db, job_id, identity.principal.user)
    if job is None:
        raise not_found("No such job.")
    return Item(data=JobStatusOut.from_row(job), meta=Meta())


__all__ = ["router"]
