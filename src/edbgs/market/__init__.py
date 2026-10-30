"""Market snapshots: commodities, station market state.

Built in Phase 7. `D-10`: latest snapshot and age only, no history table —
adding price history later is a new insert-only `market_item_history` and
none of the read paths here change.

Four modules, and the split is the point:

- `parser` turns a `Market.json` into a snapshot and knows nothing about the
  database;
- `eddn` turns a `commodity/3` message into the *same* snapshot, which is
  `D-07` (one parser, several entry points) applied to markets;
- `ingest` is the only thing that writes, so `FR-MKT-02` (latest only) and
  `FR-MKT-03` (carriers flagged, never guessed) are enforced in one place
  rather than remembered in three;
- `queries` reads, with tenancy as a SQL predicate (domain rule 7).

None of them imports a network client, and `tests/test_market_egress.py`
asserts it: `FR-MKT-06` says market data reaches no third party, and the
cheapest way to keep that true is to hold nothing that could send it.
"""

from __future__ import annotations

__all__: list[str] = []
