"""SQLAlchemy models.

Importing this package registers every mapped class on `Base.metadata`,
which is what `migrations/env.py` targets for autogenerate. Add new model
modules to the imports below when they land.
"""

from __future__ import annotations

from edbgs.models.audit import AuditLog
from edbgs.models.base import Base
from edbgs.models.bgs import (
    Activity,
    Attribution,
    Conflict,
    ConflictDay,
    Mission,
    MissionEffect,
    PresenceTick,
    Tick,
)
from edbgs.models.enums import (
    ActivityType,
    ActivityUnit,
    ConflictStatus,
    ConflictType,
    ContributionVisibility,
    IngestJobKind,
    IngestJobStatus,
    JournalFileStatus,
    JournalSource,
    MarketSource,
    MembershipStatus,
    MissionState,
    ObservationSource,
    Role,
    SquadronRelation,
    TickSource,
    TokenScope,
)
from edbgs.models.galaxy import (
    Faction,
    MonitoredSystem,
    PresenceObservation,
    StarSystem,
    Station,
)
from edbgs.models.identity import Cmdr, User, UserCmdr
from edbgs.models.ingest import (
    CmdrLocationHistory,
    IngestJob,
    JournalFile,
    RawEvent,
    RetentionPurge,
)
from edbgs.models.market import Commodity, MarketItem, MarketState
from edbgs.models.tenancy import Invitation, Membership, Squadron, SquadronFaction
from edbgs.models.tokens import ApiToken

__all__ = [
    "Activity",
    "ActivityType",
    "ActivityUnit",
    "Attribution",
    "Conflict",
    "ConflictDay",
    "ConflictStatus",
    "ConflictType",
    "ApiToken",
    "AuditLog",
    "Base",
    "Cmdr",
    "CmdrLocationHistory",
    "Commodity",
    "ContributionVisibility",
    "Faction",
    "IngestJob",
    "IngestJobKind",
    "IngestJobStatus",
    "Invitation",
    "JournalFile",
    "JournalFileStatus",
    "JournalSource",
    "MarketItem",
    "MarketSource",
    "MarketState",
    "Membership",
    "MembershipStatus",
    "Mission",
    "MissionEffect",
    "MissionState",
    "MonitoredSystem",
    "ObservationSource",
    "PresenceObservation",
    "PresenceTick",
    "RawEvent",
    "RetentionPurge",
    "Role",
    "Squadron",
    "SquadronFaction",
    "SquadronRelation",
    "StarSystem",
    "Station",
    "Tick",
    "TickSource",
    "TokenScope",
    "User",
    "UserCmdr",
]
