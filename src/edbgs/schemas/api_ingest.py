"""Request and response shapes for `/api/v1/ingest/*`.

Implements `FR-API-02` and the ingest half of 05-API.md: the plugin's
`{cmdr, fid, lines[]}` body, the `202` acknowledgements, and the job status
a client polls.

**Why `202` and not `200`.** `web` validates and enqueues; `worker` parses
(03-ARCHITECTURE.md "Processes"). A `200` would claim the events are
stored, which is not true yet and may never be — the batch could contain
nothing but unmonitored systems, which is a normal outcome rather than an
error (`UC-01` 5b). The acknowledgement says "accepted for processing" and
hands back a `job_id` to find out what happened.

**Why the batch body is validated as a model rather than read as JSON.**
Journal lines are untrusted input (`NFR-SEC-03`, domain rule 9). The caps
`FR-ING-01` and 05-API.md set — line count, byte size — are enforced before
anything is parsed, and a body that is not the declared shape is a
`validation_failed` naming the field rather than a 500 from the parser.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from edbgs.models.ingest import IngestJob


class JournalLinesIn(BaseModel):
    """`POST /ingest/journal-lines` — one batch tailed from an open journal.

    `fid` is the identity; `cmdr` is the display name the game shows and is
    used only to refresh `cmdr.name` (`FR-AUTH-05`, domain rule 1). A batch
    whose lines name a different FID than the header claims is refused: see
    `edbgs.ingest.plugin.verify_fid`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    fid: str = Field(
        min_length=1,
        max_length=32,
        description="The commander's stable `FID`, as the journal writes it.",
    )
    cmdr: str | None = Field(
        default=None,
        max_length=120,
        description="In-game commander name. Display only; never a key.",
    )
    lines: list[str] = Field(
        min_length=1,
        description=(
            "Raw journal lines, one JSON object each, in the order the game "
            "wrote them. At most 1000 per request."
        ),
    )


class IngestAcceptedOut(BaseModel):
    """`202` for an accepted journal or market submission."""

    model_config = ConfigDict(frozen=True)

    job_id: int | None = Field(
        description=(
            "Poll `GET /ingest/jobs/{id}` for the outcome. Null only when "
            "nothing was queued because every file was refused."
        )
    )
    queued: list[str] = Field(
        default_factory=list, description="Filenames accepted for processing."
    )
    rejected: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Per-file refusals, each with `filename` and `error`. Rejection "
            "is per file, so an oversized file does not fail its batch-mates "
            "(`FR-ING-02`)."
        ),
    )


class BatchAcceptedOut(BaseModel):
    """`202` for a plugin line batch: `{job_id, accepted, duplicates}`.

    `accepted + duplicates` is the number of lines sent, which is what lets
    the plugin drop the batch from its spool knowing the server has it
    (`UC-02` step 4). `duplicates` is whole-batch: a batch whose exact bytes
    we already hold is not re-queued (`D-32`), and a *partially* overlapping
    retry is deduplicated per event by the pipeline instead, so it is
    reported as accepted and stores only what is new (`FR-ING-08`).
    """

    model_config = ConfigDict(frozen=True)

    job_id: int | None = Field(
        description=(
            "The job that will parse this batch, or the job that already "
            "parsed it when `duplicates` is non-zero. Null if that earlier "
            "job has since been purged."
        )
    )
    accepted: int = Field(description="Lines queued for parsing.")
    duplicates: int = Field(
        description="Lines the server already holds, byte for byte."
    )


class JobFileOut(BaseModel):
    """One file's outcome within a job."""

    model_config = ConfigDict(frozen=True, extra="allow")

    filename: str | None = None
    status: str | None = None
    error: str | None = None


class JobStatusOut(BaseModel):
    """`GET /ingest/jobs/{id}` — `{status, progress, per_file, errors}`."""

    model_config = ConfigDict(frozen=True)

    job_id: int
    kind: str = Field(description="journal, market, plugin_batch, …")
    status: str = Field(description="queued, running, done or failed.")
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None = Field(
        default=None, description="Set only when the job itself failed."
    )
    queued: list[str] = Field(
        default_factory=list, description="Files not yet reported on."
    )
    per_file: list[JobFileOut] = Field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        return [file.error for file in self.per_file if file.error]

    @classmethod
    def from_row(cls, job: IngestJob) -> JobStatusOut:
        progress = job.progress or {}
        queued = progress.get("queued") or []
        per_file = progress.get("per_file") or []
        return cls(
            job_id=job.id,
            kind=job.kind.value,
            status=job.status.value,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            error=job.error,
            queued=[str(name) for name in queued],
            per_file=[JobFileOut.model_validate(entry) for entry in per_file],
        )


__all__ = [
    "BatchAcceptedOut",
    "IngestAcceptedOut",
    "JobFileOut",
    "JobStatusOut",
    "JournalLinesIn",
]
