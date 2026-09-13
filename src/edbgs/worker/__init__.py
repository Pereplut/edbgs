"""`worker` process: arq jobs and cron.

Implements the `worker` half of NFR-OPS-01's three-process topology
(D-06). Per 03-ARCHITECTURE.md, this is the only process (besides `eddn`)
that writes observation rows; Phase 0 registers no jobs yet — see
`settings.py` for the arq entrypoint skeleton.
"""

from __future__ import annotations

__all__: list[str] = []
