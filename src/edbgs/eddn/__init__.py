"""`eddn` process: EDDN subscriber (process skeleton).

Implements the `eddn` half of NFR-OPS-01's three-process topology (D-06:
the subscriber is a long-lived socket loop that must not block request
handling). Phase 0 only starts, logs, and shuts down cleanly on
SIGTERM/SIGINT (see `subscriber.py`); connecting to the relay,
zlib-decompressing, the galaxy gate and the monitoring filter are Phase 4
scope (03-ARCHITECTURE.md, 06-PLAN.md).

Run with: `python -m edbgs.eddn`.
"""

from __future__ import annotations

__all__: list[str] = []
