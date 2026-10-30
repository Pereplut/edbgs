"""Accepting a line batch from the EDMC plugin.

Implements `FR-ING-05` (plugin ingestion), `FR-API-02` and `UC-02`. The
division of labour is the same as for an upload: `web` validates and
enqueues, `worker` parses (03-ARCHITECTURE.md "Processes"), and the parser
is the single one all three entry points share (`D-07`).

A batch is a *fragment* of a journal, not a file: the plugin tails an open
file and sends what it has since last time, so there is no `Fileheader`
line and therefore no `(fid, fileheader_timestamp, part)` identity. Three
consequences, each of which this module has to handle rather than inherit:

1. **The FID comes from the request**, verified against any `Commander` or
   `LoadGame` line in the batch (03-ARCHITECTURE.md Stage 1: "For plugin
   batches the FID comes from the request and is verified against any
   `Commander` line present"). A batch whose lines name a different
   commander is refused, because the alternative is attributing one pilot's
   actions to another on a header they do not control.
2. **The FID must already be bound.** The upload form can offer to bind an
   unrecognised commander because a human is looking at it (`UC-01` 3a); a
   plugin posting in the background has nobody to ask, so an unbound FID is
   refused with the page that fixes it named in the message.
3. **Idempotency is answered twice** (`D-32`): once here, cheaply, by the
   hash of the batch — which is what lets the response say `duplicates` —
   and once in the pipeline, per event, which is what makes a *partially*
   overlapping retry safe (`FR-ING-08`).

Journal content is untrusted input throughout (`NFR-SEC-03`, domain rule
9): the line count and the byte size are both capped before anything is
parsed, and nothing in a line grants the batch any authority.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from edbgs.auth import audit
from edbgs.auth.audit import AuditAction
from edbgs.auth.errors import (
    ServiceError,
    cmdr_claimed,
    cmdr_not_bound,
    file_too_large,
    validation_failed,
)
from edbgs.ingest.pipeline import get_or_create_cmdr, parse_lines
from edbgs.models.enums import IngestJobKind, IngestJobStatus
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.ingest import IngestJob, JournalFile
from edbgs.settings import Settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    """What `accept_batch` decided, in the shape 05-API.md's response needs."""

    job_id: int | None
    accepted: int
    duplicates: int
    filename: str
    data: bytes
    cmdr_id: int

    @property
    def is_duplicate(self) -> bool:
        return self.job_id is None or self.accepted == 0


def batch_filename(fid: str, *, now: datetime | None = None) -> str:
    """A synthetic name for a batch, so per-file reporting has something to show.

    A batch has no filename of its own — it is a slice of a file still being
    written. The name is for humans reading the upload history and for the
    `journal_file` row an admin may need to invalidate; nothing keys on it
    (domain rule 1).
    """
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%S%fZ")
    return f"plugin-{fid}-{stamp}.jsonl"


def batch_bytes(lines: list[str]) -> bytes:
    """The batch as the parser wants it: newline-delimited JSON, UTF-8.

    Joined here rather than in the route so the hash and the parsed bytes
    are the same bytes — hashing one representation and parsing another is
    how a deduplication check comes to disagree with what was stored.
    """
    return "\n".join(line.strip() for line in lines).encode("utf-8")


def batch_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def check_caps(lines: list[str], settings: Settings) -> None:
    """Refuse an oversized batch before parsing a byte of it (`NFR-SEC-03`)."""
    if not lines:
        raise validation_failed("The batch contains no lines.")
    if len(lines) > settings.max_plugin_batch_lines:
        raise file_too_large(
            f"A batch may carry at most {settings.max_plugin_batch_lines} "
            f"lines; this one has {len(lines)}. Send it in smaller batches.",
            lines=len(lines),
            limit=settings.max_plugin_batch_lines,
        )
    size = sum(len(line.encode("utf-8")) for line in lines)
    if size > settings.max_journal_file_bytes:
        raise file_too_large(
            f"This batch is {size / 1_048_576:.1f} MB, over the "
            f"{settings.max_journal_file_bytes / 1_048_576:.0f} MB limit.",
            size=size,
            limit=settings.max_journal_file_bytes,
        )


async def resolve_bound_cmdr(
    session: AsyncSession,
    *,
    user: User,
    fid: str,
    cmdr_name: str | None,
    ip: str | None,
) -> Cmdr:
    """The commander this batch belongs to, which must already be bound.

    Unlike the upload form, there is no "bind unrecognised commanders"
    checkbox to consult: a background process must not be able to claim a
    commander silently, because the claim is what decides whose actions
    these are (`FR-AUTH-06`). An attempt on somebody else's commander is
    audited, exactly as the upload path audits it — the attempt is the
    interesting part.
    """
    cmdr = await get_or_create_cmdr(session, fid, cmdr_name)
    binding = await session.get(UserCmdr, cmdr.id)

    if binding is None:
        raise cmdr_not_bound(
            f"Commander {fid} is not bound to your account. Open your "
            f"profile on the site and bind it, then the plugin will be "
            f"accepted.",
            fid=fid,
        )
    if binding.user_id != user.id:
        audit.record(
            session,
            action=AuditAction.cmdr_bind_refused,
            target_type="cmdr",
            target_id=str(cmdr.id),
            actor_user_id=user.id,
            after={"fid": fid, "reason": "plugin_batch_for_foreign_cmdr"},
            ip=ip,
        )
        raise cmdr_claimed(
            f"Commander {fid} is bound to another account. If this is "
            f"yours, an admin can resolve it.",
            fid=fid,
        )
    return cmdr


def verify_fid(claimed: str, parsed_fid: str | None) -> None:
    """Refuse a batch whose own lines name a different commander.

    03-ARCHITECTURE.md Stage 1. The header is client-supplied and so are the
    lines, so neither is trusted over the other — what matters is that they
    agree, because a disagreement means the batch is not what it says it is
    and guessing which half to believe would put one pilot's bounties under
    another's name.
    """
    if parsed_fid is not None and parsed_fid != claimed:
        raise validation_failed(
            "The lines in this batch belong to a different commander than "
            "the request claims.",
            claimed_fid=claimed,
            fid_in_lines=parsed_fid,
        )


async def find_duplicate(
    session: AsyncSession, *, cmdr_id: int, sha256: str
) -> JournalFile | None:
    """A batch with these exact bytes already stored for this commander.

    `D-32`: the cheap half of idempotency. Indexed on `(cmdr_id, sha256)`,
    so a retried batch is answered without parsing it or waking the worker.
    An invalidated row deliberately does not count as a duplicate — the
    whole point of `FR-ING-16` is that invalidated data stays gone, and
    treating it as "already have it" would be true and useless.
    """
    statement = select(JournalFile).where(
        JournalFile.cmdr_id == cmdr_id,
        JournalFile.sha256 == sha256,
        JournalFile.invalidated_at.is_(None),
    )
    return (await session.execute(statement)).scalars().first()


async def accept_batch(
    session: AsyncSession,
    *,
    user: User,
    fid: str,
    cmdr_name: str | None,
    lines: list[str],
    settings: Settings,
    ip: str | None,
) -> BatchOutcome:
    """Validate a plugin batch and create its job (`UC-02` step 3).

    Raises `ServiceError` rather than returning a per-file result: a batch
    is one unit, so unlike an upload there is no batch-mate for it to
    succeed beside (`FR-ING-02` is about files in one request, and a line
    batch is one file's worth of lines).
    """
    check_caps(lines, settings)

    data = batch_bytes(lines)
    parsed = parse_lines(data)
    verify_fid(fid, parsed.fid)

    cmdr = await resolve_bound_cmdr(
        session,
        user=user,
        fid=fid,
        # The plugin sends the in-game name; it refreshes `cmdr.name`, which
        # is display only (`FR-AUTH-05`).
        cmdr_name=parsed.cmdr_name or cmdr_name,
        ip=ip,
    )

    digest = batch_sha256(data)
    filename = batch_filename(fid)

    existing = await find_duplicate(session, cmdr_id=cmdr.id, sha256=digest)
    if existing is not None:
        logger.info(
            "plugin.batch_duplicate",
            extra={
                "user_id": user.id,
                "journal_file_id": existing.id,
                "lines": len(lines),
            },
        )
        return BatchOutcome(
            # The job that first ingested these bytes, so a plugin that lost
            # its acknowledgement can still poll for the outcome.
            job_id=existing.ingest_job_id,
            accepted=0,
            duplicates=len(lines),
            filename=filename,
            data=data,
            cmdr_id=cmdr.id,
        )

    job = IngestJob(
        user_id=user.id,
        kind=IngestJobKind.plugin_batch,
        status=IngestJobStatus.queued,
        progress={"queued": [filename], "per_file": []},
    )
    session.add(job)
    await session.flush()

    return BatchOutcome(
        job_id=job.id,
        accepted=len(lines),
        duplicates=0,
        filename=filename,
        data=data,
        cmdr_id=cmdr.id,
    )


__all__ = [
    "BatchOutcome",
    "ServiceError",
    "accept_batch",
    "batch_bytes",
    "batch_filename",
    "batch_sha256",
    "check_caps",
    "find_duplicate",
    "verify_fid",
]
