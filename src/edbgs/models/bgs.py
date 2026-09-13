"""Ticks, resolved presences, activity, missions, attribution and conflicts.

Implements 04-DATA-MODEL.md "BGS observations and ticks" and "Activity,
missions, attribution". Phase 5 built `tick`, `presence_tick`, `mission`,
`mission_effect` and `activity`; Phase 6 adds `attribution`, `conflict` and
`conflict_day` (`FR-ATR-07`, `FR-BGS-02`).

Two shapes here differ from the spec, both recorded in the decision log:

- `mission_effect` stores a **signed integer** `influence_delta` read from
  `Influence[].Trend`, replacing `trend enum(up, down)` + `influence_marker
  text` (`D-22`). The raw four-value trend symbol is kept beside it, because
  direction and desirability are separate axes and collapsing them loses
  what attribution needs.
- `tick_id` is a **nullable** foreign key everywhere it appears. That is not
  laziness: "Assignment is recomputed when a tick's window is later
  corrected — so tick assignment is a nullable FK plus a background
  reconciler, not something written once at ingest"
  (03-ARCHITECTURE.md).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from edbgs.models.base import Base, pg_enum
from edbgs.models.enums import (
    ActivityType,
    ActivityUnit,
    ConflictStatus,
    ConflictType,
    MissionState,
    ObservationSource,
    TickSource,
)


class Tick(Base):
    """One BGS recalculation, as a half-open window `[window_start, window_end)`.

    A window rather than an instant because that is what the data supports: a
    community API gives a timestamp with good precision, inference gives a
    range between the last observation before the change and the first after
    it. Everything downstream buckets by containment, so both fit.

    Windows may not overlap — two ticks covering the same moment would make
    "the tick containing this event" ambiguous, and every activity row would
    inherit the ambiguity.
    """

    __tablename__ = "tick"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[TickSource] = mapped_column(
        pg_enum(TickSource, "tick_source"), nullable=False
    )
    # 0..1. Inference alone is provisional; agreement with the API is high.
    confidence: Mapped[float] = mapped_column(Numeric(4, 3), nullable=False)
    # How many independent systems moved together. One system changing is not
    # a tick (03-ARCHITECTURE.md) and this records how far past that it got.
    systems_agreeing: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        CheckConstraint("window_end > window_start", name="window_is_forwards"),
        Index("ix_tick_window_start", "window_start"),
    )


class PresenceTick(Base):
    """The resolved value of one `(system, faction)` cell for one tick.

    04-DATA-MODEL.md: "This is the table every UI query reads." Phase 3's
    views read `presence_observation` directly because this table did not
    exist; they move over here, and the resolution rule does not change —
    highest `observed_at`, lower `source_rank` on a tie (`D-02`).
    """

    __tablename__ = "presence_tick"

    tick_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="CASCADE"), primary_key=True
    )
    system_address: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("star_system.system_address", ondelete="CASCADE"),
        primary_key=True,
    )
    faction_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), primary_key=True
    )
    influence: Mapped[float | None] = mapped_column(Float)
    # Against the previous tick's value for the same cell. Null when there is
    # no previous tick to compare with — which is not the same as zero, and
    # storing zero would make a first sighting look like "no change".
    influence_delta: Mapped[float | None] = mapped_column(Float)
    state: Mapped[str | None] = mapped_column(String(60))
    active_states: Mapped[list[str] | None] = mapped_column(JSONB)
    pending_states: Mapped[list[str] | None] = mapped_column(JSONB)
    recovering_states: Mapped[list[str] | None] = mapped_column(JSONB)
    happiness: Mapped[str | None] = mapped_column(String(60))
    is_controlling: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    resolved_from_observation_id: Mapped[int | None] = mapped_column(BigInteger)
    resolved_source: Mapped[ObservationSource | None] = mapped_column(
        pg_enum(ObservationSource, "observation_source")
    )
    # `FR-BGS-09`: conflicting observations within a tick are retained and the
    # UI can show that a value is disputed.
    is_disputed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    resolver_version: Mapped[int] = mapped_column(Integer, nullable=False)

    __table_args__ = (
        Index("ix_presence_tick_system_faction", "system_address", "faction_id"),
    )


class Mission(Base):
    """One mission, keyed `(cmdr_id, mission_id)` (`FR-ATR-02`).

    The row survives across uploads and files, in either order: an accept and
    a completion may arrive weeks apart, and the completion may arrive first
    (`UC-09` step 5). `origin_unknown` records that second case rather than
    inventing an origin (`FR-ATR-06`).
    """

    __tablename__ = "mission"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    cmdr_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="CASCADE"), nullable=False
    )
    # The game's own id, not ours.
    mission_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str | None] = mapped_column(String(120))
    localised_name: Mapped[str | None] = mapped_column(Text)
    giver_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    target_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    origin_system_address: Mapped[int | None] = mapped_column(BigInteger)
    destination_system_address: Mapped[int | None] = mapped_column(BigInteger)
    origin_unknown: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    state: Mapped[MissionState] = mapped_column(
        pg_enum(MissionState, "mission_state"), nullable=False
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    influence_reward: Mapped[str | None] = mapped_column(String(16))
    reputation_reward: Mapped[str | None] = mapped_column(String(16))
    raw_accept_event_id: Mapped[int | None] = mapped_column(BigInteger)
    raw_resolve_event_id: Mapped[int | None] = mapped_column(BigInteger)

    __table_args__ = (
        UniqueConstraint("cmdr_id", "mission_id", name="uq_mission_cmdr_id_mission_id"),
        Index("ix_mission_state_expires_at", "state", "expires_at"),
    )


class MissionEffect(Base):
    """One influence change a mission caused, in one system, for one faction.

    Shape amended by `D-22`. The three things the real data forced:

    - `influence_delta` is signed: magnitude from the plus-run, sign from the
      `Up`/`Down` half of the trend. `'++' UpGood` is `+2`, `'+' DownBad` is
      `-1`, and `DownGood` is negative because direction and desirability are
      different axes.
    - the trend is read from `Influence[]`, never `Effects[]` — they disagree,
      and an entry can carry `Influence[]` with no `Effects[]` at all, which
      is why `effect` is nullable.
    - `system_address` comes from the `Influence[]` entry itself, not from
      the mission's destination or the giver's system.
    """

    __tablename__ = "mission_effect"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    mission_row_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("mission.id", ondelete="CASCADE"), nullable=False
    )
    system_address: Mapped[int] = mapped_column(BigInteger, nullable=False)
    faction_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), nullable=False
    )
    # Nullable: a `FactionEffects[]` entry may carry influence and no effect.
    effect: Mapped[str | None] = mapped_column(Text)
    influence_delta: Mapped[int] = mapped_column(Integer, nullable=False)
    # The raw `UpGood` / `DownBad` / `DownGood` / `UpBad` symbol, kept beside
    # the number so the valence is not lost.
    trend: Mapped[str] = mapped_column(String(16), nullable=False)
    tick_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="SET NULL")
    )

    __table_args__ = (
        Index("ix_mission_effect_mission_row_id", "mission_row_id"),
        Index("ix_mission_effect_tick_system_faction", "tick_id", "system_address", "faction_id"),
    )


class Activity(Base):
    """One normalised pilot action (`FR-ATR-01`).

    "type, magnitude, beneficiary faction, harmed faction, system, tick".
    `magnitude` carries a unit per type — credits, tonnes or a count — because
    a bounty and a tonne of cargo are not comparable numbers and pretending
    otherwise is how an attribution model becomes nonsense.
    """

    __tablename__ = "activity"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    cmdr_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("cmdr.id", ondelete="CASCADE"), nullable=False
    )
    tick_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="SET NULL")
    )
    system_address: Mapped[int | None] = mapped_column(BigInteger)
    beneficiary_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    harmed_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    activity_type: Mapped[ActivityType] = mapped_column(
        pg_enum(ActivityType, "activity_type"), nullable=False
    )
    magnitude: Mapped[float] = mapped_column(Numeric(20, 4), nullable=False)
    unit: Mapped[ActivityUnit] = mapped_column(
        pg_enum(ActivityUnit, "activity_unit"), nullable=False
    )
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # No FK: `raw_event` is partitioned, so its key is `(id, timestamp)` and a
    # single column cannot reference it. Provenance for invalidation runs
    # through `journal_file_id` (`FR-ING-16`).
    raw_event_id: Mapped[int | None] = mapped_column(BigInteger)
    journal_file_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("journal_file.id", ondelete="CASCADE")
    )
    mission_row_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("mission.id", ondelete="SET NULL")
    )
    parser_version: Mapped[int] = mapped_column(Integer, nullable=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    __table_args__ = (
        Index(
            "ix_activity_tick_system_beneficiary",
            "tick_id",
            "system_address",
            "beneficiary_faction_id",
        ),
        Index("ix_activity_cmdr_id_occurred_at", "cmdr_id", "occurred_at"),
        Index("ix_activity_journal_file_id", "journal_file_id"),
        Index("ix_activity_occurred_at", "occurred_at"),
    )


class Attribution(Base):
    """What one tick's observed movement in one cell can be accounted for.

    Implements `FR-ATR-07` and 03-ARCHITECTURE.md "Attribution model". One
    row per `(tick, system, faction)`, rewritten whenever the model or the
    underlying activity changes — it is a rollup, not a record of an event,
    so recomputing it must be safe.

    Three columns and one rule (`FR-ATR-08`, CLAUDE.md domain rule 8):

    - `observed_delta` is a **fact** in influence units, copied from
      `presence_tick.influence_delta`.
    - `explained_score` is **ordinal and unitless** — a weighted sum of our
      pilots' recorded actions. It is never rendered as a percentage and
      never as a prediction.
    - `residual` is in influence units and is the part of the observed
      movement our records do not account for. It is an *interpretation*,
      and `D-29` records how the ordinal score becomes the share that is
      subtracted.

    `model_version` is the (weights, scale) pair that produced the row, so a
    change of weights leaves the old rows readable rather than silently
    reinterpreted.
    """

    __tablename__ = "attribution"

    tick_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="CASCADE"), primary_key=True
    )
    system_address: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("star_system.system_address", ondelete="CASCADE"),
        primary_key=True,
    )
    faction_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), primary_key=True
    )
    # Null when the cell has no previous tick to measure against. Not zero:
    # a first sighting is not "no change" (the same rule `presence_tick`
    # applies to `influence_delta`).
    observed_delta: Mapped[float | None] = mapped_column(Numeric(12, 8))
    explained_score: Mapped[float] = mapped_column(
        Numeric(16, 4), nullable=False, server_default="0"
    )
    residual: Mapped[float | None] = mapped_column(Numeric(12, 8))
    activity_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    # Per activity type: count, total magnitude, unit and weighted subtotal.
    # The panel renders this rather than re-querying, and it is what makes a
    # stored row explainable after the weights have moved on.
    breakdown: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    model_version: Mapped[int] = mapped_column(Integer, nullable=False)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # `FR-ATR-10`: a journal value diverging from EDDN for the same tick
    # beyond tolerance is flagged for officer review rather than overwriting
    # silently. The flag lives here because the tick is the unit of review.
    is_divergent: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    divergence: Mapped[float | None] = mapped_column(Numeric(12, 8))

    __table_args__ = (
        Index("ix_attribution_system_faction", "system_address", "faction_id"),
        Index(
            "ix_attribution_divergent",
            "is_divergent",
            postgresql_where=text("is_divergent"),
        ),
    )


class Conflict(Base):
    """One war, civil war or election between two factions (`FR-BGS-02`).

    Built from the game's own `Conflicts[]` array rather than inferred from
    two factions sharing a `War` state: the array names both sides, their
    stakes and their won-day scores, and inference from state lists cannot
    recover who is fighting whom.

    Keyed on the system and the **unordered** faction pair — `faction_a_id`
    is always the lower id — so the same conflict seen from two journals
    that list the sides in different orders is one row, not two. Won days
    are stored per side in `conflict_day`, which is what makes the pairing
    order irrelevant to the data rather than merely tidy.
    """

    __tablename__ = "conflict"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    system_address: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("star_system.system_address", ondelete="CASCADE"),
        nullable=False,
    )
    type: Mapped[ConflictType] = mapped_column(
        pg_enum(ConflictType, "conflict_type"), nullable=False
    )
    faction_a_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), nullable=False
    )
    faction_b_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[ConflictStatus] = mapped_column(
        pg_enum(ConflictStatus, "conflict_status"), nullable=False
    )
    started_tick_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="SET NULL")
    )
    resolved_tick_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="SET NULL")
    )
    winner_faction_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("faction.id", ondelete="SET NULL")
    )
    # The stake each side is playing for, resolved from the station name the
    # journal gives to the `MarketID` that is the actual key (domain rule 1).
    # Null is the normal case: 505 of 1,866 sides in the corpus name none.
    stake_a_market_id: Mapped[int | None] = mapped_column(BigInteger)
    stake_b_market_id: Mapped[int | None] = mapped_column(BigInteger)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    __table_args__ = (
        CheckConstraint("faction_a_id < faction_b_id", name="factions_ordered"),
        Index("ix_conflict_system_status", "system_address", "status"),
        Index(
            "uq_conflict_open_pair",
            "system_address",
            "faction_a_id",
            "faction_b_id",
            "type",
            unique=True,
            postgresql_where=text("status <> 'resolved'"),
        ),
    )


class ConflictDay(Base):
    """One tick's score line in a conflict (`FR-BGS-02`, "daily score").

    A conflict is decided by won days, so the series of `(score_a, score_b)`
    *is* the history. Keyed by tick rather than by calendar day because a
    tick is the BGS's own unit and a calendar day may contain none or two.
    """

    __tablename__ = "conflict_day"

    conflict_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("conflict.id", ondelete="CASCADE"), primary_key=True
    )
    tick_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tick.id", ondelete="CASCADE"), primary_key=True
    )
    score_a: Mapped[int] = mapped_column(Integer, nullable=False)
    score_b: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[ConflictStatus] = mapped_column(
        pg_enum(ConflictStatus, "conflict_status"), nullable=False
    )
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source: Mapped[ObservationSource] = mapped_column(
        pg_enum(ObservationSource, "observation_source"), nullable=False
    )

    __table_args__ = (Index("ix_conflict_day_conflict_id", "conflict_id"),)
