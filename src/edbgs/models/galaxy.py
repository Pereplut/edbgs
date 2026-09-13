"""Galaxy reference tables: systems, stations, factions and the monitoring list.

Global and shared across squadrons (`FR-TEN-01`) — only `monitored_system`
carries a `squadron_id`, because *which* systems a squadron watches is
tenant data while the systems themselves are not (`FR-TEN-04`: a system may
be monitored by several squadrons, ingested once and read by each).

Keys are `system_address` and `market_id`, never names (`D-03`, CLAUDE.md
domain rule 1). Names are display only and change.

06-PLAN.md lists these tables under Phase 3, but Phase 2's own acceptance
criteria require the monitoring filter and stored presence observations, and
neither is possible without them. Phase 2 therefore creates and writes them;
Phase 3 adds EDSM resolution, backfill and the pages that read them. Noted
in 06-PLAN.md rather than left as a silent divergence.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base, pg_enum
from edbgs.models.enums import ObservationSource


class Faction(Base):
    """A BGS minor faction. Global and shared across squadrons (`FR-TEN-01`)."""

    __tablename__ = "faction"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, nullable=False)
    allegiance: Mapped[str | None] = mapped_column(String(40))
    government: Mapped[str | None] = mapped_column(String(40))
    is_player_faction: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    edsm_id: Mapped[int | None] = mapped_column(Integer)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class StarSystem(Base):
    """A star system, keyed by its 64-bit `SystemAddress`.

    Header fields carry `updated_at`/`updated_source` rather than being
    treated as static: the sample data shows `Population` changing between
    two sessions for the same system (04-DATA-MODEL.md).
    """

    __tablename__ = "star_system"

    system_address: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    x: Mapped[float | None] = mapped_column(Float)
    y: Mapped[float | None] = mapped_column(Float)
    z: Mapped[float | None] = mapped_column(Float)
    population: Mapped[int | None] = mapped_column(BigInteger)
    allegiance: Mapped[str | None] = mapped_column(String(40))
    government: Mapped[str | None] = mapped_column(String(60))
    security: Mapped[str | None] = mapped_column(String(60))
    economy_primary: Mapped[str | None] = mapped_column(String(60))
    economy_secondary: Mapped[str | None] = mapped_column(String(60))
    controlling_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_source: Mapped[ObservationSource | None] = mapped_column(
        pg_enum(ObservationSource, "observation_source")
    )

    __table_args__ = (Index("ix_star_system_name", "name"),)


class Station(Base):
    """A station or carrier, keyed by its 64-bit `MarketID`.

    `is_carrier` is decided from `StationType`, never from the shape of the
    data: a carrier's market is structurally identical to a Coriolis's
    (04-DATA-MODEL.md "Notes from the sample data").
    """

    __tablename__ = "station"

    market_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    system_address: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("star_system.system_address", ondelete="SET NULL")
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    station_type: Mapped[str | None] = mapped_column(String(60))
    is_carrier: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    controlling_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    distance_ls: Mapped[float | None] = mapped_column(Float)
    pad_large: Mapped[int | None] = mapped_column(SmallInteger)
    pad_medium: Mapped[int | None] = mapped_column(SmallInteger)
    pad_small: Mapped[int | None] = mapped_column(SmallInteger)
    services: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    economies: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    landing_pads: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_source: Mapped[ObservationSource | None] = mapped_column(
        pg_enum(ObservationSource, "observation_source")
    )

    __table_args__ = (
        # Carriers are excluded from default views (`FR-MKT-03`), so the
        # index that serves those views excludes them too.
        Index(
            "ix_station_system_address_not_carrier",
            "system_address",
            postgresql_where=text("is_carrier = false"),
        ),
    )


class MonitoredSystem(Base):
    """A system one squadron watches. The only tenant-scoped galaxy row.

    Removal is `removed_at`, not a delete: "Removing a system stops ingestion
    but retains all previously collected data" (`FR-MON-03`).
    """

    __tablename__ = "monitored_system"

    squadron_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("squadron.id", ondelete="CASCADE"), primary_key=True
    )
    system_address: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    added_by: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("user.id", ondelete="SET NULL")
    )
    added_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    priority: Mapped[int | None] = mapped_column(SmallInteger)
    note: Mapped[str | None] = mapped_column(Text)
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PresenceObservation(Base):
    """One observed (system, faction) presence at one moment, from one source.

    Observations are append-only facts. Conflicting observations within a
    tick are all retained (`FR-BGS-09`); the resolved per-tick value lives in
    `presence_tick`, which Phase 5 adds.
    """

    __tablename__ = "presence_observation"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    system_address: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("star_system.system_address", ondelete="CASCADE"), nullable=False
    )
    faction_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), nullable=False
    )
    influence: Mapped[float | None] = mapped_column(Float)
    state: Mapped[str | None] = mapped_column(String(60))
    active_states: Mapped[list[str] | None] = mapped_column(JSONB)
    pending_states: Mapped[list[str] | None] = mapped_column(JSONB)
    recovering_states: Mapped[list[str] | None] = mapped_column(JSONB)
    happiness: Mapped[str | None] = mapped_column(String(60))
    is_controlling: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[ObservationSource] = mapped_column(
        pg_enum(ObservationSource, "observation_source"), nullable=False
    )
    source_rank: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    # FR-ING-15: every stored observation records the client version it came
    # from, so a gate bug is recoverable by deleting a version rather than by
    # guessing which rows are wrong.
    game_version: Mapped[str | None] = mapped_column(String(32))
    cmdr_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="SET NULL")
    )
    # No foreign key: `raw_event` is partitioned, so its primary key is
    # `(id, timestamp)` and a single-column reference cannot target it.
    # Provenance is carried by `journal_file_id`, which is what invalidation
    # actually acts on (`FR-ING-16`).
    raw_event_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_file_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("journal_file.id", ondelete="CASCADE")
    )
    tick_id: Mapped[int | None] = mapped_column(BigInteger)
    parser_version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")

    __table_args__ = (
        # 04-DATA-MODEL.md's uniqueness rule, and the reason re-uploading a
        # file derives no duplicate presences (06-PLAN.md Phase 2). `cmdr_id`
        # is coalesced because NULLs do not collide in a unique index, so an
        # EDDN row (no CMDR) would otherwise be insertable without limit.
        Index(
            "uq_presence_observation_cell",
            "system_address",
            "faction_id",
            "observed_at",
            "source",
            text("coalesce(cmdr_id, 0)"),
            unique=True,
        ),
        Index(
            "ix_presence_observation_system_faction_observed",
            "system_address",
            "faction_id",
            "observed_at",
        ),
        # Invalidating a source must be able to find its derived rows
        # cheaply (`FR-ING-16`).
        Index("ix_presence_observation_journal_file_id", "journal_file_id"),
    )
