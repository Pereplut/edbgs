"""Enumerations shared by the identity and tenancy models.

Implements the role model in 01-REQUIREMENTS.md (`FR-AUTH-07`,
`FR-TEN-01/03/06`) and the token scopes in `FR-API-03`.

`admin` is deliberately absent from `Role`: it is global, not per squadron,
and lives on `user.is_global_admin` (01-REQUIREMENTS.md "Roles are per
squadron, except `admin` which is global").
"""

from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    """Per-squadron role. Ranked `pilot` < `officer` < `admiral`."""

    pilot = "pilot"
    officer = "officer"
    admiral = "admiral"


class MembershipStatus(StrEnum):
    """Membership state. Blocking suspends a membership, never an account (`AS-06`)."""

    active = "active"
    blocked = "blocked"


class ContributionVisibility(StrEnum):
    """Who may see per-CMDR contribution breakdowns (`FR-TEN-06`, `AS-08`)."""

    aggregate_only = "aggregate_only"
    officers = "officers"
    members = "members"


class SquadronRelation(StrEnum):
    """How a squadron frames a faction (`FR-TEN-03`)."""

    home = "home"
    ally = "ally"
    hostile = "hostile"
    neutral = "neutral"


class TokenScope(StrEnum):
    """API token scopes (`FR-API-03`). A `read` token cannot ingest, and vice versa."""

    read = "read"
    ingest = "ingest"


class ObservationSource(StrEnum):
    """Where an observation came from, ranked by `D-02`: journals > EDDN > EDSM."""

    journal = "journal"
    eddn = "eddn"
    edsm = "edsm"


# Lower rank wins a tie on `observed_at` (03-ARCHITECTURE.md "Source
# precedence"). Stored on the row as `source_rank` so a query can order by it
# without a join or a CASE expression.
SOURCE_RANK: dict[ObservationSource, int] = {
    ObservationSource.journal: 1,
    ObservationSource.eddn: 2,
    ObservationSource.edsm: 3,
}


class JournalSource(StrEnum):
    """How a journal file reached us (`journal_file.source`)."""

    upload = "upload"
    plugin = "plugin"


class JournalFileStatus(StrEnum):
    """Outcome of parsing one file, reported per file on the upload page."""

    pending = "pending"
    done = "done"
    rejected = "rejected"
    failed = "failed"


class IngestJobKind(StrEnum):
    """What an `ingest_job` is doing (04-DATA-MODEL.md `ingest_job.kind`)."""

    journal = "journal"
    market = "market"
    plugin_batch = "plugin_batch"
    edsm_backfill = "edsm_backfill"
    reprocess = "reprocess"


class IngestJobStatus(StrEnum):
    """Job lifecycle, polled by the upload page (`FR-ING-04`)."""

    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"


class TickSource(StrEnum):
    """How a tick was detected (`FR-BGS-07`, 03-ARCHITECTURE.md "Tick detection").

    `api_confirmed` means both signals agreed within tolerance. `inferred`
    alone is provisional, and every view built on it says so.
    """

    api = "api"
    inferred = "inferred"
    api_confirmed = "api_confirmed"


class MissionState(StrEnum):
    """Mission lifecycle (`FR-ATR-02`), surviving across uploads and files."""

    accepted = "accepted"
    completed = "completed"
    failed = "failed"
    abandoned = "abandoned"
    expired = "expired"


class ConflictType(StrEnum):
    """War, civil war or election (`FR-BGS-02`).

    These are the game's own `Conflicts[].WarType` symbols, verified against
    the corpus: 457 `war`, 239 `civilwar`, 237 `election` and nothing else.
    They are symbols rather than display text, so they are safe to key on
    (CLAUDE.md domain rule 11).
    """

    war = "war"
    civilwar = "civilwar"
    election = "election"


class ConflictStatus(StrEnum):
    """Where a conflict is in its lifecycle (`FR-BGS-02`).

    The game reports `Conflicts[].Status` as `pending`, `active` or the
    **empty string** — 110 of 933 entries in the corpus. Empty means the
    conflict is no longer running, and 59 of those carry a 4-0 won-day score,
    which is a finished war. `resolved` is therefore our symbol for the
    game's absence of one (`D-30`); it is never read from a journal.
    """

    pending = "pending"
    active = "active"
    resolved = "resolved"


class ActivityType(StrEnum):
    """Normalised pilot actions (`FR-ATR-01`).

    One member per row of 04-DATA-MODEL.md's event mapping, plus the three
    mission outcomes. Adding a member here without adding the event to that
    table is the wrong order (CLAUDE.md domain rule 5).
    """

    # Missions
    mission_completed = "mission_completed"
    mission_failed = "mission_failed"
    mission_abandoned = "mission_abandoned"
    # Combat and crime
    bounty_issued = "bounty_issued"
    combat_bond_issued = "combat_bond_issued"
    capship_bond = "capship_bond"
    bounty_redeemed = "bounty_redeemed"
    bond_redeemed = "bond_redeemed"
    fine_paid = "fine_paid"
    crime_committed = "crime_committed"
    died = "died"
    # Trade and exploration
    trade_sell = "trade_sell"
    trade_buy = "trade_buy"
    cartographics = "cartographics"
    exobiology = "exobiology"
    bartender_sale = "bartender_sale"
    search_rescue = "search_rescue"


class ActivityUnit(StrEnum):
    """What `activity.magnitude` counts. Per type, per 04-DATA-MODEL.md.

    `occurrences` rather than `count`: `str.count` is a method, and a
    `StrEnum` member of that name shadows it — which type checking catches
    but a plain `Enum` would not.
    """

    credits = "credits"
    tonnes = "tonnes"
    occurrences = "occurrences"


class MarketSource(StrEnum):
    """Where a market snapshot came from (`market_state.source`).

    Narrower than `ObservationSource` on purpose: EDSM publishes no market
    data, so a third member would be a state the code must handle and the
    galaxy can never produce.
    """

    journal = "journal"
    eddn = "eddn"
