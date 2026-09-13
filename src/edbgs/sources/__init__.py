"""Third-party data sources.

EDSM (`edsm`) from Phase 3; the community tick API from Phase 5. Every
client here talks to a service this project does not control, so every one
of them obeys the same rules (CLAUDE.md "Async and error handling"): an
explicit timeout, a bounded retry with jitter, and a typed failure result
that a caller must handle rather than an exception that escapes into a
request.

Nothing in this package is a source of truth. `D-02` ranks these below
first-party journals and EDDN, and `D-01` forbids fetching from Inara at
all — those are outbound links only.
"""

from __future__ import annotations

from edbgs.sources.backfill import BackfillResult, backfill_system, resolve_and_record
from edbgs.sources.edsm import EdsmClient, EdsmFailure, SystemCandidate, SystemFactions

__all__ = [
    "BackfillResult",
    "EdsmClient",
    "EdsmFailure",
    "SystemCandidate",
    "SystemFactions",
    "backfill_system",
    "resolve_and_record",
]
