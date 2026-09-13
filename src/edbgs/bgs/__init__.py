"""BGS reading: presence resolution, ticks and attribution.

Phase 3 provides `presence` — resolving the current value of each
`(system, faction)` cell from `presence_observation` by the precedence rule
in 03-ARCHITECTURE.md. Ticks and the `presence_tick` table that eventually
backs these reads arrive in Phase 5; attribution in Phase 6.
"""

from __future__ import annotations

from edbgs.bgs.presence import (
    ResolvedPresence,
    SystemSummary,
    monitored_system_addresses,
    monitored_systems_for,
    presences_in_system,
    presences_of_faction,
)

__all__ = [
    "ResolvedPresence",
    "SystemSummary",
    "monitored_system_addresses",
    "monitored_systems_for",
    "presences_in_system",
    "presences_of_faction",
]
