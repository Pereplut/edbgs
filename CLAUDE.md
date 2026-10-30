# CLAUDE.md — working conventions for `edbgs`

Read `00-OVERVIEW.md` first. The spec set is the source of truth; this file is how to work against it.

## Spec discipline

- Requirement IDs (`FR-*`, `NFR-*`), use case IDs (`UC-*`), decisions (`D-*`), open questions (`OQ-*`) and assumptions (`AS-*`) are **stable**. Never renumber. Supersede, don't rewrite.
- Every non-trivial module docstring names the requirements it implements, e.g. `Implements FR-ING-08, FR-ING-09.`
- If code must contradict the spec, update the spec in the same change and note it in the decision log. Silent divergence is the failure mode to avoid.
- When a task touches an `OQ-*`, stop and ask rather than inventing an answer.

## Language and tooling

- Python 3.12. `mypy --strict` and `ruff` must pass; no `# type: ignore` without a reason on the same line.
- Full annotations on every public function. `from __future__ import annotations` in every module.
- Pydantic v2 for all boundary data (HTTP bodies, journal events, config). SQLAlchemy 2.0 typed ORM (`Mapped[...]`) for persistence. Never pass an ORM object to a template — map to a Pydantic view model.
- `pytest` + `pytest-asyncio`. Fixtures from real journal files under `tests/fixtures/journals/`, never hand-written JSON when a real sample exists.
- Alembic for every schema change, including data migrations. No `create_all` outside tests.

## Async and error handling

- Route handlers, worker jobs and the EDDN loop are `async`. Blocking calls go through `asyncio.to_thread`.
- Every external call (EDSM, EDDN, tick API) has an explicit timeout, bounded retry with jitter, and a typed failure result. No bare `except`.
- Every async UI action has an explicit loading state (HTMX `hx-indicator`) and a rendered error state. A spinner that can never resolve is a bug.
- Ingestion is idempotent everywhere: assume every message and file arrives more than once, out of order.

## Domain rules that are easy to get wrong

1. `SystemAddress` and `MarketID` are the keys. Names are display only.
2. All datetimes are timezone-aware UTC. A naive datetime reaching the DB is a test failure.
3. Never insert `"FleetCarrier"` as a faction — it is a synthetic `StationFaction.Name`.
4. Location context is resolved from `cmdr_location_history` by timestamp, never from "the current system" of the parse loop.
5. The whitelist in `04-DATA-MODEL.md §Event mapping` is exhaustive. Adding an event to storage requires adding it there first.
6. Credits, loadouts, chat and materials must never reach the database, not even inside a raw payload.
7. Tenancy is enforced in the query layer. A template that filters by squadron is a security bug.
8. `explained_score` is ordinal. Never render it as a percentage or as a prediction.
9. Journal content is untrusted user input. It never grants authorisation and is never rendered unescaped.
10. Live and Legacy are different galaxies sharing the same `SystemAddress`. Gate on `gameversion` before anything else; a Legacy row in Live history is invisible corruption.
11. Never match on a `*_Localised` string. Key on symbols and numeric ids; localised text is display only.
12. Bad data is removed by invalidating its source file or batch, never by editing or deleting derived rows in place.
13. Anything reachable from outside the host goes through the proxy. Application containers publish no ports.

## Layout

```
src/edbgs/
  api/          # FastAPI routers: html/, v1/
  auth/         # sessions, tokens, permissions
  ingest/       # parser, dedup, context, filters, derivations
  eddn/         # subscriber process
  sources/      # edsm, tick api clients
  bgs/          # ticks, presence resolution, attribution
  market/
  models/       # SQLAlchemy
  schemas/      # Pydantic
  views/        # view models for templates
  worker/       # arq jobs and cron
templates/      # Jinja2, partials/ for HTMX fragments
static/         # stylesheet and vendored JS; served from our own origin so the CSP needs no 'unsafe-inline'
plugin/sich/    # the EDMC plugin: copied into EDMC's plugin folder, never imported by the server.
                # Stdlib only, and it must not import `edbgs` — only `load.py` may touch EDMC or tkinter.
scripts/        # local dev helpers, not part of a deployment
migrations/
tests/
docs/
```

## Definition of done for any task

Types pass, tests pass, migration included if the schema moved, requirement IDs referenced in the docstring, error and loading paths handled, and no new spec divergence left unrecorded.
