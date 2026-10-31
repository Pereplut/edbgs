"""View models for the upload, job-status and invalidation pages.

Implements the rendering half of FR-UI-06 (upload page with per-file
progress and per-file result) and `UC-01` step 6.

CLAUDE.md: never pass an ORM object to a template. Everything the ingest
templates touch is defined here, including the decision of *how* a result
reads — "0 stored" after a re-upload is a success, not a failure, and saying
so is this layer's job rather than the template's.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel

from edbgs.ingest.reprocess import Period
from edbgs.models.enums import IngestJobStatus
from edbgs.models.identity import Cmdr
from edbgs.models.ingest import IngestJob, JournalFile


class FileResultView(BaseModel):
    """One row of the per-file results table."""

    filename: str
    status: str
    events_read: int = 0
    events_stored: int = 0
    events_duplicate: int = 0
    events_discarded: int = 0
    events_unknown: int = 0
    events_backfilled: int = 0
    malformed_lines: int = 0
    presences_written: int = 0
    error: str | None = None
    note: str | None = None

    @property
    def is_rejected(self) -> bool:
        return self.status in {"rejected", "failed"}

    @property
    def summary(self) -> str:
        """A sentence a pilot can act on, rather than six raw counters.

        `UC-01` 5a and 5b are both *successes* that look like failures if
        reported as bare numbers: a re-upload stores nothing, and a file with
        no monitored-system activity stores nothing. Both are said plainly.
        """
        if self.error:
            return self.error
        if self.note:
            # A market file counts commodity lines, not events, so the
            # journal counters below would describe it as "nothing to store".
            return self.note
        if self.events_stored == 0 and self.events_duplicate > 0:
            return (
                f"Already processed — {self.events_duplicate} events were "
                f"already stored, {self.events_stored} new."
            )
        if self.events_stored == 0:
            return (
                "Nothing to store: this file has no activity in a monitored "
                "system. That is a normal result, not an error."
            )
        parts = [f"{self.events_stored} events stored"]
        if self.presences_written:
            parts.append(f"{self.presences_written} faction presences")
        if self.events_backfilled:
            parts.append(
                f"{self.events_backfilled} earlier events placed by this file's timeline"
            )
        if self.events_duplicate:
            parts.append(f"{self.events_duplicate} already seen")
        if self.events_discarded:
            parts.append(f"{self.events_discarded} not relevant")
        if self.events_unknown:
            parts.append(f"{self.events_unknown} unrecognised events")
        if self.malformed_lines:
            parts.append(f"{self.malformed_lines} unreadable lines")
        return ", ".join(parts) + "."

    @classmethod
    def from_progress(cls, entry: dict[str, Any]) -> FileResultView:
        return cls.model_validate(entry)


class IngestJobView(BaseModel):
    """A job as the polled status partial renders it (`FR-ING-04`)."""

    id: int
    status: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None
    queued: list[str]
    files: list[FileResultView]

    @property
    def is_finished(self) -> bool:
        return self.status in {IngestJobStatus.done.value, IngestJobStatus.failed.value}

    @property
    def total_stored(self) -> int:
        return sum(file.events_stored for file in self.files)

    @classmethod
    def from_row(cls, job: IngestJob) -> IngestJobView:
        progress = job.progress or {}
        entries = progress.get("per_file", [])
        return cls(
            id=job.id,
            status=job.status.value,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            error=job.error,
            queued=list(progress.get("queued", [])),
            files=[
                FileResultView.from_progress(entry)
                for entry in entries
                if isinstance(entry, dict)
            ],
        )


class JournalFileView(BaseModel):
    """A stored file, as the admin invalidation page lists it (`FR-ING-16`)."""

    id: int
    filename: str
    cmdr_fid: str | None
    cmdr_name: str | None
    uploaded_at: datetime
    game_version: str | None
    status: str
    events_stored: int
    invalidated_at: datetime | None
    invalidation_reason: str | None

    @property
    def is_invalidated(self) -> bool:
        return self.invalidated_at is not None

    @classmethod
    def from_row(cls, journal_file: JournalFile, cmdr: Cmdr | None) -> JournalFileView:
        return cls(
            id=journal_file.id,
            filename=journal_file.filename,
            cmdr_fid=cmdr.fid if cmdr else None,
            cmdr_name=cmdr.name if cmdr else None,
            uploaded_at=journal_file.uploaded_at,
            game_version=journal_file.game_version,
            status=journal_file.status.value,
            events_stored=journal_file.events_stored,
            invalidated_at=journal_file.invalidated_at,
            invalidation_reason=journal_file.invalidation_reason,
        )


class MonitoredSystemView(BaseModel):
    """One row of a squadron's monitoring list (`FR-MON-04`)."""

    system_address: int
    name: str | None
    priority: int | None
    note: str | None
    added_at: datetime
    presence_observations: int

    @property
    def display_name(self) -> str:
        """Names are display only; the address is the identity (`D-03`)."""
        return self.name or f"System {self.system_address}"

class ReprocessPeriodView(BaseModel):
    """One month on the admin reprocess page (`FR-ING-14`).

    `reprocessable` is false for a period whose raw events the retention
    purge has dropped. Such a period is still listed and its derived rows are
    still real - they are simply no longer rebuildable, and `reason` says so
    rather than leaving a disabled control to be guessed at.
    """

    month: datetime
    raw_events: int
    reprocessable: bool
    reason: str | None = None

    @property
    def label(self) -> str:
        return f"{self.month:%B %Y}"

    @property
    def slug(self) -> str:
        """`YYYY-MM`, as the reprocess route takes it."""
        return f"{self.month:%Y-%m}"

    @classmethod
    def from_period(cls, period: Period) -> ReprocessPeriodView:
        return cls(
            month=period.month,
            raw_events=period.raw_events,
            reprocessable=period.reprocessable,
            reason=period.reason,
        )

