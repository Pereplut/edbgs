"""Ingestion tables: files, jobs, raw events and the CMDR position timeline.

Implements the storage half of FR-ING-01..16 and NFR-PRIV-01/02. Shapes
follow 04-DATA-MODEL.md "Raw ingestion".

`raw_event` is **partitioned by month on `timestamp`** so that the retention
purge (`FR-ING-12`) is a `DROP TABLE` on a partition rather than a delete of
hundreds of millions of rows. Two consequences fall out of that and are worth
stating where someone will read them:

- Postgres requires every unique constraint on a partitioned table to include
  the partition key, so the primary key is `(id, timestamp)` and the dedup
  index is `(dedup_hash, timestamp)`. That is *not* a weakening: `timestamp`
  is one of the inputs to `dedup_hash`, so two rows sharing a hash share a
  timestamp and therefore land in the same partition. Uniqueness on the pair
  is uniqueness on the hash.
- There is deliberately no `DEFAULT` partition. An event whose timestamp has
  no partition should fail loudly at insert rather than pile up in a catch-all
  that can never be dropped; `edbgs.ingest.partitions` creates the month it
  needs before writing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base, pg_enum
from edbgs.models.enums import (
    IngestJobKind,
    IngestJobStatus,
    JournalFileStatus,
    JournalSource,
    ObservationSource,
)


class JournalFile(Base):
    """One uploaded journal file. Survives invalidation as the record of it.

    Unique on `(cmdr_id, fileheader_timestamp, part)` — the file-level
    idempotency key from `FR-ING-08`. A repeat upload short-circuits to
    per-event dedup rather than being rejected outright, because partial
    files exist in the wild (03-ARCHITECTURE.md Stage 2).
    """

    __tablename__ = "journal_file"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    cmdr_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="SET NULL")
    )
    fileheader_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    part: Mapped[int | None] = mapped_column(Integer)
    filename: Mapped[str] = mapped_column(String(260), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[JournalSource] = mapped_column(
        pg_enum(JournalSource, "journal_source"), nullable=False
    )
    game_version: Mapped[str | None] = mapped_column(String(32))
    game_build: Mapped[str | None] = mapped_column(String(64))
    uploaded_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    ingest_job_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("ingest_job.id", ondelete="SET NULL")
    )
    status: Mapped[JournalFileStatus] = mapped_column(
        pg_enum(JournalFileStatus, "journal_file_status"),
        nullable=False,
        server_default=JournalFileStatus.pending.value,
    )
    events_read: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    events_stored: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    events_discarded: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    events_duplicate: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    events_unknown: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)

    # FR-ING-16: invalidation is never a delete. The row survives as the
    # record of what was removed and why.
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidated_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    invalidation_reason: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint(
            "cmdr_id",
            "fileheader_timestamp",
            "part",
            name="uq_journal_file_cmdr_id_fileheader_timestamp_part",
        ),
        Index("ix_journal_file_ingest_job_id", "ingest_job_id"),
        # Answers "have I already stored these exact bytes for this
        # commander" for a plugin batch, which is how
        # `/ingest/journal-lines` reports `duplicates` without parsing the
        # batch (`D-32`). Not unique: a repeat *upload* of a file is
        # allowed and short-circuits to per-event dedup.
        Index("ix_journal_file_cmdr_id_sha256", "cmdr_id", "sha256"),
    )


class IngestJob(Base):
    """One queued unit of ingestion work, polled by the client (`FR-ING-04`)."""

    __tablename__ = "ingest_job"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    kind: Mapped[IngestJobKind] = mapped_column(
        pg_enum(IngestJobKind, "ingest_job_kind"), nullable=False
    )
    status: Mapped[IngestJobStatus] = mapped_column(
        pg_enum(IngestJobStatus, "ingest_job_status"),
        nullable=False,
        server_default=IngestJobStatus.queued.value,
    )
    progress: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_ingest_job_user_id_created_at", "user_id", "created_at"),)


class RawEvent(Base):
    """A retained journal line, whitelisted and stripped before it got here.

    Only events on the whitelist in 04-DATA-MODEL.md reach this table, and
    `LoadGame` arrives with credits, ship and loan already removed at parse
    time — before the row is constructed, not filtered on read
    (`NFR-PRIV-01`, `FR-ING-11`).

    Every read path and the reprocess job filter `WHERE is_invalid = false`
    (`FR-ING-16`).
    """

    __tablename__ = "raw_event"
    __table_args__ = (
        # The partition key must be part of every unique constraint; see the
        # module docstring for why that costs nothing here.
        PrimaryKeyConstraint("id", "timestamp", name="pk_raw_event"),
        UniqueConstraint("dedup_hash", "timestamp", name="uq_raw_event_dedup_hash_timestamp"),
        Index("ix_raw_event_cmdr_id_timestamp", "cmdr_id", "timestamp"),
        Index("ix_raw_event_event_timestamp", "event", "timestamp"),
        Index("ix_raw_event_journal_file_id", "journal_file_id"),
        Index("ix_raw_event_system_address_timestamp", "system_address", "timestamp"),
        {"postgresql_partition_by": "RANGE (timestamp)"},
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    # Null for EDDN messages: the uploader is used for deduplication only and
    # is never stored against a CMDR (03-ARCHITECTURE.md Stage 1).
    cmdr_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="SET NULL")
    )
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    system_address: Mapped[int | None] = mapped_column(BigInteger)
    market_id: Mapped[int | None] = mapped_column(BigInteger)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    journal_file_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("journal_file.id", ondelete="SET NULL")
    )
    source: Mapped[ObservationSource] = mapped_column(
        pg_enum(ObservationSource, "observation_source"), nullable=False
    )
    game_version: Mapped[str | None] = mapped_column(String(32))
    dedup_hash: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    # False when no timeline row preceded the event, e.g. a first upload that
    # starts mid-session. A later backfill pass re-resolves it
    # (03-ARCHITECTURE.md Stage 3).
    context_resolved: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    is_invalid: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    parser_version: Mapped[int] = mapped_column(Integer, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RetentionPurge(Base):
    """One execution of the raw-event retention purge (`FR-ING-12`, `OQ-05`).

    The row exists for the sake of `boundary`, which is the thing the purge
    destroys information about: once a partition is dropped, nothing in the
    database says those raw events ever existed, so a reprocess
    (`FR-ING-14`) over that period would silently rebuild derived rows from
    an empty source and look like it had succeeded. The boundary is what lets
    the UI mark those periods non-reprocessable instead.

    `boundary` is the start of the oldest partition still retained *after*
    this purge, not `now - retention_days`. Partitions are dropped whole, so
    the oldest surviving one usually begins earlier than the nominal cutoff;
    recording the cutoff would overstate what we no longer have.

    Append-only. A later purge adds a row with a newer boundary, and the
    current boundary is the newest of them - never an update, because the
    history of what was dropped and when is the audit trail for an operation
    that is not reversible.
    """

    __tablename__ = "retention_purge"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    executed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Null when the scheduled job ran it rather than an admin pressing the
    # button; `SET NULL` because deleting the operator must not delete the
    # record of what was purged.
    executed_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    # The setting in force at the time, so a later change to it does not
    # retroactively reinterpret this row.
    retention_days: Mapped[int] = mapped_column(Integer, nullable=False)
    # Start of the oldest partition retained after this purge. Raw events
    # before it no longer exist.
    boundary: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Partition names, oldest first. Empty when the purge found nothing to
    # drop, which is the normal case on most days and is still recorded.
    partitions_dropped: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default="[]"
    )
    rows_dropped: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")


class CmdrLocationHistory(Base):
    """Where a commander was, and when. Four columns by design.

    `NFR-PRIV-02`: location events for unmonitored systems are stored as
    `(cmdr, timestamp, system_address, market_id)` only — no payload. This is
    the one exception to "discard unmonitored" (`D-09`, `AS-03`), because a
    jump through an unmonitored system determines the context of every event
    after it.

    The context lookup is `ORDER BY at DESC LIMIT 1` over `(cmdr_id, at <= ts)`,
    which the primary key already serves.
    """

    __tablename__ = "cmdr_location_history"

    cmdr_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="CASCADE"), primary_key=True
    )
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    system_address: Mapped[int | None] = mapped_column(BigInteger)
    market_id: Mapped[int | None] = mapped_column(BigInteger)
