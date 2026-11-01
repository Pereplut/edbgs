# Sich (`edbgs`)

**Sich** is the name the site presents; `edbgs` is the codename kept by the repository, the
Python package, the Compose project and the `EDBGS_` settings prefix.

Private, multi-squadron web tool for tracking Elite: Dangerous Background Simulation (BGS)
state and market data for a squadron's monitored systems, fed by player journals, EDDN and
EDSM.

Not a public tool: access is invite-only and data is squadron-scoped. See the spec set at the
repo root (`00-OVERVIEW.md` through `07-OPEN-QUESTIONS.md`) for the design; `CLAUDE.md` for
working conventions.

## Status

**Phase 9 (hardening) complete**, per `06-PLAN.md` — every requirement with an ID is
implemented. Rate limiting is deferred post-v1 (`D-39`): it is named in Phase 9's scope
line and by no requirement anywhere, and what it should protect is a threat-model
decision rather than an implementation one.

- Phase 0 — skeleton: application factory, settings, structured logging, `/healthz`, Alembic
  chain, Compose topology (`proxy`, `web`, `worker`, `eddn`, `postgres`, `redis`).
- Phase 1 — identity and tenancy: `user`, `cmdr`, `user_cmdr`, `squadron`, `squadron_faction`,
  `membership`, `invitation`, `api_token`, `audit_log` (plus `faction`, which squadron settings
  reference). Login, password change, invitation flow with the privacy notice, squadron CRUD,
  the role matrix as a dependency layer, audit writes, and the `create-admin` CLI.
- Phase 2 — journal ingestion: the parser and its six stages (normalise, galaxy gate, dedup,
  location context, whitelist/strip, monitoring filter, derive), `raw_event` partitioned by
  month, `journal_file`, `ingest_job`, `cmdr_location_history`, `star_system`, `station`,
  `monitored_system`, `presence_observation`, the arq ingest job, the upload page with
  per-file results, CMDR binding at upload, a minimal monitoring list, and admin
  invalidation.

- Phase 3 — system and faction views: an EDSM client with explicit timeouts, bounded
  retries and typed failures; system resolution by name with disambiguation; on-demand
  backfill as a worker job; the system page, the sortable monitored-systems page, the
  faction page, home-faction highlighting, staleness marks and outbound Inara links.

- Phase 4 — EDDN and EDSM: the `eddn` subscriber (ZeroMQ, zlib, schema filter, galaxy
  gate, monitoring filter, reconnect with jittered backoff and stall detection), the
  twice-daily EDSM poll, `/healthz` reporting EDDN and EDSM ages, and the external health
  check in `scripts/healthcheck.py`.

- Phase 5 — ticks, missions and activity: tick detection, inferred from observed
  influence movement and confirmed against EDCD's community tick detector now that
  `OQ-02` is answered (`D-35`); the `presence_tick`
  resolver with per-tick influence deltas, the reconciler that reassigns rows when a tick
  window is corrected, the mission lifecycle across files in either order, mission effects
  as signed integers, activity derivation from the event mapping, the expiry job, and the
  tick and activity pages.

- Phase 6 — attribution and conflicts: the ordinal weight model, the
  per-tick attribution rollup with observed delta, explained score and
  residual, the attribution panel on the tick page, war / civil war /
  election tracking with per-tick won-day score lines, and the officer data
  review page where journal and EDDN disagree.

- Phase 7 — market: the `Market.json` parser and the commodity reference
  keyed on game id and symbol, `market_state` as a latest-only snapshot per
  station, `market_item` written as a transactional replace, `Market.json`
  accepted on the same upload form as a journal, EDDN `commodity/3` stored,
  the station page with its full commodity table and per-station staleness,
  the commodity search across monitored systems, and carrier flagging.

- Phase 8 — plugin and API: bearer-token authentication for `/api/v1` with
  the `read`/`ingest` scope split, the published OpenAPI document at
  `/api/v1/openapi.json`, every read endpoint in `05-API.md`'s table
  (systems, one system, its tick-bucketed influence series, its
  visibility-filtered activity, factions, stations, commodity search, ticks,
  per-tick attribution, `/me`), the ingest endpoints the plugin needs
  (`journal`, `journal-lines`, `market`, job status), the shared envelope
  with cursor pagination, 05-API.md's error model as the only failure shape,
  and the EDMC plugin in `plugin/sich` — batching, a durable SQLite spool,
  jittered backoff, and a hard stop with a message when a token is revoked.

- Phase 9 — hardening: raw-event retention purge by monthly partition drop with a
  recorded boundary, the reprocess job and the UI that marks pre-boundary periods
  non-reprocessable, the encrypted backup and restore runbook, `make seed`, read-only
  maintenance mode, Prometheus metrics at `/metrics`, `/healthz` completed with queue
  depth and the one-hour parse-failure rate, the external check's queue-depth alert,
  and the load harness that measured p95 326 ms against a 500 ms budget.

## The EDMC plugin

`plugin/sich` is installed into EDMC's own plugins folder, not deployed with
the server; `plugin/README.md` covers installing it, the token it needs, and
how to read its status line. It imports nothing but the standard library,
which is why the repository's test suite can drive its whole policy without
EDMC present.

Ticks are **inferred** from observed influence movement and marked provisional: which
community tick API to use is still an open question (`OQ-02`), and guessing at one would
write confident, wrong boundaries into influence history.

Attribution is deliberately modest. The observed influence change is a fact; the explained
score is an ordinal rank of what our own pilots did, never a percentage and never a
prediction (`FR-ATR-08`); and the split between explained and unaccounted is labelled as
the interpretation it is (`D-29`). There is no contribution leaderboard: `FR-ATR-09` was
withdrawn from v1 by the answer to `OQ-09` (`D-28`).

Conflicts come from the game's own `Conflicts[]` array rather than being inferred from
faction states (`D-30`) — the array names both sides, their stakes and their won days,
and state lists cannot say who is fighting whom.

Market data goes nowhere. Nothing in the application forwards a price to EDDN, Inara or
anyone else (`FR-MKT-06`), and that is asserted structurally rather than promised: the
market package imports no network client, every outbound host in the source is on a
three-entry allowlist with a reason, and the EDDN socket is a `SUB` socket, which has no
send path at all. EDDN market coverage is deliberately narrower than a `Market.json`
upload (`D-31`): `commodity/3` carries no commodity id, no `SystemAddress` and no
`StationType`, so it fills in prices for stations the squadron has already docked at and
refuses to guess at anything else — a market that *might* be a fleet carrier's is not
stored, because carriers are excluded from default views and a wrong guess puts one in
front of every pilot.

## First run

```powershell
Copy-Item .env.example .env
```

Then edit `.env`:

- **`EDBGS_SECRET_KEY`** — required. It signs session cookies, and the app refuses to start
  with `EDBGS_ENV=production` unless it is set:
  ```powershell
  python -c "import secrets; print(secrets.token_urlsafe(48))"
  ```
- **`POSTGRES_PASSWORD`** — set it *before* the first `docker compose up`. Postgres reads it
  only when initialising an empty data volume.

```powershell
docker compose up --build -d
```

Caddy (`proxy`) is the only container publishing a host port (`NFR-OPS-05`); `web`, `worker`,
`eddn`, `postgres` and `redis` are reachable only on the internal Compose network. The site is
served at `https://localhost` (self-signed by Caddy's internal CA for the default
`EDBGS_DOMAIN=localhost`; set a real domain for a public deployment and drop `tls internal`
from the `Caddyfile`). `/healthz` reports database, Redis and worker liveness.

### Create the first account

Registration is invite-only and there is no public sign-up endpoint (`FR-AUTH-01`), so the
first admin is created on the host:

```powershell
docker compose exec web python -m edbgs.cli create-admin --email you@example.com --display-name "Your Name"
```

The password is prompted for, or read from `EDBGS_ADMIN_PASSWORD`. Sign in at
`https://localhost/login`, create a squadron, and invite an officer from
`/squadrons/<slug>/invitations`. There is no mail server (`AS-05`): the invitation link is
shown once, and you send it yourself. It is valid for 24 hours
(`EDBGS_INVITATION_TTL_HOURS`) or until it is used, whichever comes first.

### Uploading journals

Add at least one system to a squadron's monitoring list first
(`/squadrons/<slug>/systems`, by name or `SystemAddress`) — the ingest filter is the union
of monitored systems across all squadrons, so an upload into an empty list correctly stores
nothing. Adding by name resolves against EDSM and queues a backfill, so the system page has
data before anybody flies there. Then upload from
`/upload`; parsing happens in the `worker` process and the page polls for per-file results.

The same form takes `Market.json` (`FR-MKT-01`). The game overwrites that file every time
you open a commodity market, and the journal itself carries only a stub with no prices in
it, so it has to be uploaded as a file. Only the latest snapshot per station is kept
(`FR-MKT-02`): an older one is refused with a message rather than silently ignored. Upload
the journal beside it — a market for a station nothing has ever docked at is refused,
because nothing says whether it is a fleet carrier.

Only whitelisted events for monitored systems are stored. Credits, cargo, loadouts,
materials and chat are dropped before anything is written, and a commander's position is
kept as a four-column timeline so events carrying no system of their own can still be
placed.

### Before you invite anyone

`templates/_privacy_notice.html` describes accurately what the software stores, but it does
not name a data controller. Review it, fill that in, and bump
`EDBGS_PRIVACY_NOTICE_VERSION` whenever you change the text (`NFR-PRIV-04`).

## Development

```powershell
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

The deployment Compose file publishes no database port, which is right for a server and
unhelpful for a dev machine. Use the dev overlay, which binds Postgres and Redis to
`127.0.0.1` only:

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d postgres redis
```

On an existing data volume, create the test database once by hand:

```powershell
docker compose exec postgres psql -U edbgs -d postgres -c "CREATE DATABASE edbgs_test"
```

Then:

```powershell
# Web app (dev server)
.venv\Scripts\python.exe -m uvicorn edbgs.main:app --reload

# Worker (arq)
.venv\Scripts\python.exe -m arq edbgs.worker.settings.WorkerSettings

# EDDN subscriber skeleton
.venv\Scripts\python.exe -m edbgs.eddn
```

## Monitoring the deployment

`/healthz` reports database, Redis, worker, EDDN and EDSM status, plus queue depth and
the one-hour parse-failure rate — 05-API.md's full shape. The subsystem blocks carry
current readings and never flip the overall status; the external check owns the
thresholds (`D-24`). A number that could not be read is reported as `null`, never as
zero: an empty queue and an unreachable Redis are different facts, and an alert on depth
could never fire if the second looked like the first.

`NFR-OPS-06` requires an **external** check, because a monitor inside the stack dies with
it (`AS-15`). `scripts/healthcheck.py` depends on nothing but the standard library, so copy
it to the host's cron or, better, a second machine:

```
*/5 * * * * python /path/to/healthcheck.py --url https://your-host/healthz     --notify https://ntfy.sh/your-private-topic --quiet
```

It exits non-zero when EDDN's last message is older than an hour, the last EDSM poll is
older than 18 hours, the worker has gone quiet, the queue is deeper than
`--queue-max-depth` (200 jobs by default), or a dependency check is failing — so cron
alerts even without `--notify`. That is all three of `NFR-OPS-06`'s thresholds; the
queue-depth one was quoted in the script's own docstring and unimplemented until Phase 9,
because nothing exposed the depth. `OQ-10` answered the channel: a Discord webhook, though
any URL that accepts a POST body works.

It needs no credential — `/healthz` is deliberately anonymous, and queue depth being on it
rather than only in token-gated `/metrics` is what keeps the external check that way.

## Local development data

```sh
make services migrate seed
```

`make seed` (`NFR-OPS-07`) writes a synthetic squadron, three systems, three
factions, four ticks with influence movement either side of them, and some
activity to attribute — then runs the **real** resolver and attribution
rollup over it, so the pages show the numbers the code produces rather than
numbers the seed asserted.

Everything is invented. It has to be: `tests/fixtures/` is real commanders'
journals supplied out of band and is not in the repository, so a clone has
nothing to seed from — and a dev dataset built from real journals would put
other people's flight history on every contributor's laptop. Seeded system
addresses sit above `9_000_000_000_000`, which no real `SystemAddress`
reaches, so a seeded row is identifiable forever.

It refuses a database that already holds data, because it writes an admin
account whose password is printed in `scripts/seed.py`. `make reseed`
truncates everything and seeds again — only ever point it at a throwaway
local database.

Running the app outside Compose over plain HTTP? Set
`EDBGS_SESSION_COOKIE_SECURE=false`, or the session cookie is never sent back
and the login form fails CSRF with "This form expired".

`make` with no target lists the rest.

## Metrics

`NFR-OPS-04` — events ingested, parse failures, EDDN lag, queue depth — at
`/metrics` in Prometheus exposition format.

Off by default. Set `EDBGS_METRICS_TOKEN` to a long random value and have the
scraper send it as a bearer token; without a token configured the endpoint
404s, and a wrong token 404s too, so it never confirms its own existence.

```sh
curl -H "Authorization: Bearer $EDBGS_METRICS_TOKEN" https://localhost/metrics
```

Unlike `/healthz`, which is deliberately anonymous for the external check,
metrics carry ingest volumes and queue depth — an activity signal rather than
up/down.

The numbers come from Redis and Postgres rather than an in-process registry,
because `eddn` and `worker` publish no ports of their own (`NFR-OPS-05`), so
a scraper only ever reaches `web`; `D-38` sets out why that rules
`prometheus_client` out rather than being a preference. An unreadable source
**omits** its metric instead of reporting zero: a queue depth of 0 and an
unreachable Redis are different facts.

## Load testing

```sh
make loaddata   # 200 systems, 365 ticks, ~286k observations (a few minutes)
make loadtest   # 20 concurrent users against a system page
```

`NFR-PERF-01` asks for p95 < 500 ms on a system page with 12 months of
history. Last measured: **p95 326 ms** over 400 samples at 20 concurrent
users. The figures and the two defects the measurement exposed are recorded
in `06-PLAN.md` under Phase 9.

The harness reports p50/p95/p99 and the maximum, never a mean alone, and
refuses to report a percentile at all unless every sample was a `200` — a run
that measured login redirects is fast and meaningless. The budget check is
the script's exit code rather than a test, because a percentile measured on a
CI runner describes the runner's neighbours.

Running outside Compose, point it at the right services:

```sh
EDBGS_REDIS_URL=redis://127.0.0.1:6379/0 EDBGS_SESSION_COOKIE_SECURE=false EDBGS_DATABASE_URL=postgresql+asyncpg://edbgs:edbgs@127.0.0.1:5432/edbgs   make loadtest
```

## Maintenance mode

Before a migration (`NFR-OPS-07`):

```sh
docker compose exec web python -m edbgs.cli maintenance-on
# ... run the migration ...
docker compose exec web python -m edbgs.cli maintenance-off
```

Read-only, not an outage: pages keep working with a banner, and anything that
would change data is refused with `503` and `Retry-After`. `/healthz` keeps
answering so the external check does not alert through planned work.

The EDMC plugin needs no help — `503` is what its classifier already treats
as retryable, so a batch sent mid-migration is spooled on the pilot's machine
and replayed afterwards. Nothing is lost and nobody re-uploads.

**[`docs/RUNBOOK-migrations.md`](docs/RUNBOOK-migrations.md) is the
procedure**, including stopping `worker` and `eddn` (neither reads the flag),
what to do if a migration fails halfway, and the one case read-only mode does
not cover — a migration that changes what the pages themselves read.

## Backups

One command, encrypted at rest (`NFR-OPS-02`, `NFR-PRIV-04`):

```sh
./scripts/backup.sh
```

It dumps straight into gpg over a pipe — the plaintext never reaches the
disk — then verifies the archive and deletes it if it is not a complete
dump. Restore with:

```sh
./scripts/restore.sh backups/edbgs-<stamp>.sql.gpg edbgs_restored
```

The target database is required and is deliberately never the live one.

**[`docs/RUNBOOK-backup-restore.md`](docs/RUNBOOK-backup-restore.md) is the
procedure**, and it is self-contained: creating the passphrase, scheduling,
verifying an archive, restoring beside the live database, comparing the two,
and swapping over. It also records what the dump does *not* contain — Redis,
`.env`, and the pilots' plugin spools — because a restore that gets the
database back and nothing else is only a partial recovery.

## Database migrations

```powershell
.venv\Scripts\python.exe -m alembic upgrade head
.venv\Scripts\python.exe -m alembic downgrade base
.venv\Scripts\python.exe -m alembic check      # models vs. migrations, no drift
```

`web` runs `alembic upgrade head` on start, so a `docker compose up` after a schema change
migrates itself.

## Quality gates

```powershell
.venv\Scripts\python.exe -m ruff check .
.venv\Scripts\python.exe -m mypy --strict src tests
.venv\Scripts\python.exe -m pytest
```

`python scripts/journal_corpus.py` reports what the journal fixture corpus contains and
which whitelisted events are still unfixtured; `--select` picks the smallest set of files
covering every event present, for use as a fast-tier fixture set.

`python scripts/make_synthetic_fixtures.py` regenerates `tests/fixtures/synthetic/` — the
Legacy, non-English and split-session journals the real corpus cannot supply.

Tests marked `db` need a real Postgres and Redis on `127.0.0.1:5432` / `127.0.0.1:6379` (the
dev overlay above). Without them those tests skip with a reason; run
`pytest -m "not db"` to deselect the tier explicitly.
