"""Accepting an upload: caps, CMDR binding, and queueing the work.

Implements FR-ING-01/02/04 and `UC-01`. The division of labour matters:
`web` validates and enqueues, `worker` parses. "web — request handling,
rendering, enqueueing. Never parses a journal inline" (03-ARCHITECTURE.md).

Rejection is per file, not per batch (`FR-ING-02`): an oversized or
unreadable file is refused with its own reason while its batch-mates
proceed. That is a Phase 2 acceptance criterion ("A 5 MB file is rejected
while its batch-mates succeed"), and it is why every check here produces a
`FileResult` rather than raising.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import audit
from edbgs.auth.audit import AuditAction
from edbgs.ingest.pipeline import FileResult, get_or_create_cmdr, parse_lines
from edbgs.market.parser import looks_like_market_file
from edbgs.models.enums import IngestJobKind, IngestJobStatus, JournalFileStatus
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.ingest import IngestJob
from edbgs.settings import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UploadedFile:
    """One file as it arrived from the browser."""

    filename: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass
class AcceptedFile:
    """A file that passed validation and is ready for the worker."""

    filename: str
    data: bytes
    cmdr_id: int


@dataclass
class AcceptedMarket:
    """A `Market.json` that passed validation and is ready for the worker.

    It carries no `cmdr_id`, unlike `AcceptedFile`: the file has no `FID`
    and no `Commander` line, so there is no commander to bind it to. Guessing
    one from the uploader's bindings would attribute a market to whichever
    commander happened to be bound first (`market_state.cmdr_id` stays null).
    """

    filename: str
    data: bytes


@dataclass
class UploadOutcome:
    """The result of accepting a batch: what was queued and what was refused."""

    job_id: int | None
    accepted: list[AcceptedFile]
    rejected: list[FileResult]
    markets: list[AcceptedMarket] = field(default_factory=list)


def check_size(file: UploadedFile, settings: Settings) -> FileResult | None:
    """Reject an oversized file with a reason naming the limit (`FR-ING-01`)."""
    if file.size == 0:
        return FileResult(
            filename=file.filename,
            status=JournalFileStatus.rejected,
            error="The file is empty.",
        )
    if file.size > settings.max_journal_file_bytes:
        limit_mb = settings.max_journal_file_bytes / 1_048_576
        return FileResult(
            filename=file.filename,
            status=JournalFileStatus.rejected,
            error=(
                f"This file is {file.size / 1_048_576:.1f} MB, over the "
                f"{limit_mb:.0f} MB per-file limit. Split the session or raise "
                f"the limit."
            ),
        )
    return None


async def resolve_cmdr(
    session: AsyncSession,
    *,
    user: User,
    fid: str | None,
    cmdr_name: str | None,
    bind_unknown: bool,
    ip: str | None,
) -> tuple[Cmdr | None, str | None]:
    """Find the commander this file belongs to, or explain why it cannot.

    `UC-01` step 3: the FID must be bound to the uploading user.

    - bound to this user: accepted.
    - bound to another user: refused and **audited** (`FR-AUTH-06`) — the
      attempt is the interesting part, not the refusal.
    - unbound: bound to this user when they asked for it on the form,
      otherwise refused with an instruction (`UC-01` 3a, "the server offers
      to bind it").
    """
    if not fid:
        return None, (
            "No commander could be identified in this file — it has no "
            "Commander or LoadGame line."
        )

    cmdr = await get_or_create_cmdr(session, fid, cmdr_name)
    binding = await session.get(UserCmdr, cmdr.id)

    if binding is not None:
        if binding.user_id == user.id:
            return cmdr, None
        audit.record(
            session,
            action=AuditAction.cmdr_bind_refused,
            target_type="cmdr",
            target_id=str(cmdr.id),
            actor_user_id=user.id,
            after={"fid": fid, "reason": "upload_of_foreign_cmdr"},
            ip=ip,
        )
        return None, (
            f"Commander {fid} is bound to another account. If this is yours, "
            f"an admin can resolve it."
        )

    if not bind_unknown:
        return None, (
            f"Commander {fid} is not bound to your account. Tick "
            f"'bind unrecognised commanders to me', or bind it on your "
            f"profile page first."
        )

    session.add(UserCmdr(cmdr_id=cmdr.id, user_id=user.id, bound_by=user.id))
    audit.record(
        session,
        action=AuditAction.cmdr_bound,
        target_type="cmdr",
        target_id=str(cmdr.id),
        actor_user_id=user.id,
        after={"fid": fid, "via": "upload"},
        ip=ip,
    )
    logger.info("ingest.cmdr_bound_on_upload", extra={"user_id": user.id, "fid": fid})
    return cmdr, None


async def accept_upload(
    session: AsyncSession,
    *,
    user: User,
    files: list[UploadedFile],
    settings: Settings,
    bind_unknown: bool,
    ip: str | None,
) -> UploadOutcome:
    """Validate a batch, create the job row, and return what to enqueue.

    Creates no job when nothing survived validation: a job with no work
    would sit at `done` with an empty result and tell the uploader nothing.
    """
    accepted: list[AcceptedFile] = []
    markets: list[AcceptedMarket] = []
    rejected: list[FileResult] = []

    for file in files:
        too_big = check_size(file, settings)
        if too_big is not None:
            rejected.append(too_big)
            continue

        # 05-API.md `POST /upload`: "Multi-file journal / `Market.json`
        # upload". A market file skips CMDR resolution entirely rather than
        # failing it — it has no commander in it to resolve, and refusing it
        # for that would reject every `Market.json` ever uploaded.
        if looks_like_market_file(file.filename, file.data):
            markets.append(AcceptedMarket(filename=file.filename, data=file.data))
            continue

        parsed = parse_lines(file.data)
        cmdr, problem = await resolve_cmdr(
            session,
            user=user,
            fid=parsed.fid,
            cmdr_name=parsed.cmdr_name,
            bind_unknown=bind_unknown,
            ip=ip,
        )
        if cmdr is None:
            rejected.append(
                FileResult(
                    filename=file.filename,
                    status=JournalFileStatus.rejected,
                    error=problem,
                )
            )
            continue

        accepted.append(
            AcceptedFile(filename=file.filename, data=file.data, cmdr_id=cmdr.id)
        )

    if not accepted and not markets:
        return UploadOutcome(job_id=None, accepted=[], rejected=rejected)

    job = IngestJob(
        user_id=user.id,
        # One job per batch, and `kind` names what is in it. A batch of
        # nothing but market files is a market job; any journal in it makes
        # it a journal job, because that is the work that dominates it.
        kind=IngestJobKind.journal if accepted else IngestJobKind.market,
        status=IngestJobStatus.queued,
        progress={
            "queued": [
                *(file.filename for file in accepted),
                *(market.filename for market in markets),
            ],
            "per_file": [result.as_progress() for result in rejected],
        },
    )
    session.add(job)
    await session.flush()

    return UploadOutcome(
        job_id=job.id, accepted=accepted, rejected=rejected, markets=markets
    )


async def load_job(session: AsyncSession, job_id: int, user: User) -> IngestJob | None:
    """A job, scoped to its owner.

    Jobs are personal: another user's job is not found rather than
    forbidden, for the same reason a squadron they are not in is not found
    (05-API.md "Auth").
    """
    statement = select(IngestJob).where(IngestJob.id == job_id)
    if not user.is_global_admin:
        statement = statement.where(IngestJob.user_id == user.id)
    return (await session.execute(statement)).scalar_one_or_none()


def mark_running(job: IngestJob) -> None:
    job.status = IngestJobStatus.running
    job.started_at = datetime.now(UTC)


def mark_finished(job: IngestJob, results: list[FileResult], error: str | None) -> None:
    """Record the per-file outcomes and close the job.

    `progress` is replaced rather than mutated: SQLAlchemy tracks JSONB by
    identity, so mutating the dict in place leaves the change unflushed.
    """
    job.status = IngestJobStatus.failed if error else IngestJobStatus.done
    job.finished_at = datetime.now(UTC)
    job.error = error
    progress = dict(job.progress)
    progress["per_file"] = [
        *progress.get("per_file", []),
        *[result.as_progress() for result in results],
    ]
    progress.pop("queued", None)
    job.progress = progress
