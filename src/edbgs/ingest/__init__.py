"""Journal ingestion: one parser, three entry points (`D-07`).

The web upload (Phase 2), the EDMC plugin POST (Phase 8) and the EDDN
subscriber (Phase 4) all produce the same normalised event stream and run
the same six stages, so a parser fix never requires redeploying the client
plugin.

Stage order and the reasoning behind it are in `pipeline`; the stages
themselves are one module each so that each can be tested without a
database where it does not need one.

**This module deliberately re-exports nothing.** It used to lift
`ingest_journal_file`, `parse_lines`, `FileResult` and `PARSER_VERSION` up
to the package, which meant importing *any* submodule — `edbgs.ingest.derive`
included — first executed `pipeline`. From Phase 6 the dependency runs both
ways: `pipeline` derives conflicts through `edbgs.bgs.conflicts`, and that
module needs `FactionCache` from `edbgs.ingest.derive`. With the re-exports
in place the cycle closed, and whether it raised depended on which module an
entry point happened to import first — the test suite was fine, a script
starting from `edbgs.bgs.conflicts` was not.

Import the submodule you want (`from edbgs.ingest.pipeline import ...`).
"""

from __future__ import annotations
