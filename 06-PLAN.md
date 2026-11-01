# 06 — Development plan

Each phase ends in something deployable and demonstrable. Acceptance criteria are testable statements, not activities. Sizes are relative effort, not calendar promises.

---

## Phase 0 — Skeleton (S)

Repo, Compose (`proxy`, `web`, `worker`, `eddn`, `postgres`, `redis`), settings via `pydantic-settings`, Alembic baseline, structured logging, `/healthz`, CI running `ruff` + `mypy --strict` + `pytest`.

**Done when:**
- `docker compose up` yields a page at `/healthz` reporting DB and Redis healthy; CI is green on an empty test suite; one migration applies and rolls back cleanly.
- Caddy is the only container publishing a port; `docker compose ps` shows no host binding on `web`, `postgres` or `redis` (`NFR-OPS-05`).

---

## Phase 1 — Identity and tenancy (M)

Tables: `user`, `cmdr`, `user_cmdr`, `squadron`, `squadron_faction`, `membership`, `invitation`, `api_token`, `audit_log`. Login, password change, invitation flow, squadron CRUD, role checks as a dependency layer, audit writes, admin bootstrap CLI (`create-admin`).

**Done when:**
- A CLI-created admin can create a squadron, invite an officer, who invites a pilot, who logs in.
- An officer of squadron A cannot see, block, or invite into squadron B — asserted by test, not by inspection.
- An officer inviting at role `officer` is refused.
- Every role change and block appears in the audit log with before/after.
- Blocking a pilot removes their access to that squadron only.
- Invitation acceptance shows the privacy notice and records the acknowledged version and timestamp; an unacknowledged account cannot upload (`NFR-PRIV-04`).

---

## Phase 2 — Journal ingestion (L) — the core

Journal parser (Pydantic discriminated unions), galaxy gate, dedup, `cmdr_location_history` context resolution, whitelist/strip, monitoring filter, `raw_event` partitioned by month, `journal_file`, `ingest_job`, arq worker, upload page with per-file results, CMDR binding, invalidation columns and the admin invalidate action.

**Done when:**
- A representative sample of `tests/fixtures/journals/` ingests without error and stores presence observations for its systems. The corpus is 713 files / 383,335 lines / 183 MB across two commanders (04-DATA-MODEL.md "Notes from the sample data"), which is far too much to parse on every `pytest` run: the fast tier asserts against a small curated set (`python scripts/journal_corpus.py --select` picks the smallest set covering every event present — currently 4 files, 6,020 lines), and a separate opt-in tier ingests the whole corpus to prove throughput (`NFR-PERF-02`) and that nothing in it crashes the parser. *Divergence recorded (`D-36`):* the opt-in tier was never built - no marker exists to opt into and no test measures elapsed time, so `NFR-PERF-02` has no automated evidence. The sentence above is also wrong about the fast tier: two tests (`test_influence.py`, `test_conflicts_parsing.py`) do parse all 185 MB on every run, deliberately, because that survey is what `D-30` and `OQ-01` rest on. They read lines rather than ingest them, so the parser half is unasserted as well. Closing it needs a synthesised ~4 MiB journal; the largest real fixture is 1.9 MB.
- Re-uploading the same file stores zero new events and reports it.
- Uploading the two files in reverse order produces byte-identical derived rows.
- A 5 MB file is rejected while its batch-mates succeed.
- An unknown event name is counted, not fatal.
- No `ReceiveText`, `Loadout`, `Cargo` or credits value exists anywhere in the DB after ingesting the samples — asserted by a test that greps the tables.
- A `Bounty` event with no system field resolves to the correct system via the timeline table, including when its file is uploaded after later files.
- A Legacy (3.8) journal is rejected whole, with the reason shown to the uploader, and stores nothing (`FR-ING-15`).
- A journal from a non-English client produces the same rows as its English equivalent — asserted by a fixture pair, not by inspection (`FR-ING-17`). *Scope amended:* the original wording named commodity and mission rows, and neither table exists until Phases 7 and 5. Phase 2 asserts the invariant `FR-ING-17` actually states — that nothing keys on a `*_Localised` string — over the rows Phase 2 produces: presences, factions and the system header. The commodity and mission form of the same assertion belongs to the phases that create those tables.
- Invalidating a file removes its derived rows and leaves the `journal_file` record with reason and actor; re-uploading the same file does not resurrect the data (`FR-ING-16`).

---

## Phase 3 — System and faction views (M)

*Table note:* `star_system`, `faction`, `station`, `monitored_system` and `presence_observation` were **created in Phase 2**, because Phase 2's own acceptance criteria require the monitoring filter and stored presence observations and neither is possible without them. Phase 2 also ships a minimal officer add/remove by `SystemAddress`, without which the filter has nothing to filter on. What remains here is EDSM resolution and backfill, and the pages that read the tables. Officer add/remove monitoring with EDSM resolution and backfill. System page, monitored systems page, faction page, Inara outbound links.

**Done when:**
- An officer adds a system by name and it appears with EDSM-backfilled faction data within one job cycle. *Amended (`D-23`):* the original said "influence history". EDSM's factions endpoint returns present state per faction with its own `lastUpdate`, not a series, so the backfill seeds the present — which is what makes the page useful immediately (`UC-04` step 5). A real history would need a source that does not exist.
- The system page renders factions, influence, states and stations from ingested journal data.
- A per-tick influence **delta** is deliberately absent until Phase 5: a difference between two arbitrary observations is not the quantity `FR-BGS-01` asks for, and showing it under that name would be worse than omitting it.
- The monitored systems page sorts by home-faction influence and by data age.
- The faction page lists every monitored system where the faction is present.
- Removing a system stops ingestion and retains history.

---

## Phase 4 — EDDN and EDSM (M)

`eddn` process: subscribe, zlib-decompress, schema filter, monitoring filter, write observations. EDSM twice-daily poll. Source precedence resolver.

*Scope note:* `commodity/3`, `outfitting/2` and `shipyard/2` are subscribed and counted (`FR-ING-06`) but not stored — `market_state` and its relatives arrive in Phase 7, and storing them now would mean inventing a shape the spec has not settled. The source precedence resolver was built in Phase 3 (`edbgs.bgs.presence`); Phase 4 adds the EDDN rows it has to choose between.

**Done when:**
- The subscriber runs 24 h without manual restart and survives a forced relay disconnect. *Verification note:* a 24-hour soak is a deployment observation, not a test. What is asserted automatically is the machinery that makes it possible — jittered capped backoff, stall detection on a silent socket, and one bad message never ending the loop.
- A monitored system nobody in the squadron visited gets updated presences from EDDN.
- Where journal and EDDN observations exist for the same cell, the journal value is displayed and the EDDN row is retained.
- `/healthz` reports EDDN last-message age and last EDSM poll.
- The subscriber's memory is flat over 24 h under full relay load. *Verification note:* asserted as the property that produces it — the subscriber's own state does not grow with the number of messages seen (counter keys are bounded by the number of outcomes, not by traffic) and the socket has a bounded receive high-water mark, so a slow consumer drops rather than queues. The 24-hour figure itself is observed on the deployment.
- Legacy messages on the relay are counted and never written; a Live and a Legacy message for the same `SystemAddress` produce exactly one observation (`FR-ING-15`).
- The external health check fires an alert when the `eddn` container is stopped, and recovers when it restarts (`NFR-OPS-06`).

---

## Phase 5 — Ticks, missions, activity (L)

`tick` with API + inferred detection, `presence_tick` resolver, tick reconciler, `activity`, `mission`, `mission_effect`, mission lifecycle and expiry job, activity views.

*Scope note (`D-26`, now superseded by `D-35`):* the **inferred** detector was complete at the end of this phase; the community tick API half was not, because `OQ-02` was still open. None of the acceptance criteria below depended on the API — it decides whether ticks are `api_confirmed`, not whether they exist — so answering `OQ-02` was an upgrade rather than a blocker.

*Completed after Phase 8 (`D-35`):* `OQ-02` is answered — EDCD's detector at <https://tick.edcd.io/> — and the API half is implemented: a ten-minute poll confirms the latest tick, a daily job reconciles the detector's own 96-hour lookback so a tick inferred late still gets confirmed, and the API can contribute a tick for a period we had no observations either side of. Confirmation sets `source`, `confidence` and `detected_at` and deliberately does not narrow the window; an unreachable API leaves every inferred tick untouched. The client's contract was verified against the live service, which is the one thing `D-26` insisted on before anything was written against it.

**Done when:**
- A mission accepted in one uploaded file and completed in another is a single `completed` record with effects attributed to the completion tick.
- The same holds when the files are uploaded in reverse order.
- A mission with no resolution is `expired` after `expires_at + 10 days`, not before.
- A `MissionCompleted` with no matching accept is stored with `origin_unknown = true`.
- Influence deltas per tick match hand-computed values for a fixture spanning three ticks. The fixture and its expected deltas are written out as a table in `tests/test_ticks.py`, so the test states the arithmetic rather than restating whatever the code produces.
- Correcting a tick window reassigns the affected activity rows.

---

## Phase 6 — Attribution and conflicts (M)

`attribution` rollup, ordinal weight config, residual computation, attribution panel, `conflict` + `conflict_day` tracking.

*Scope note (`D-28`):* `FR-ATR-09` (contribution leaderboards) is **withdrawn** by the answer to `OQ-09` — no leaderboard is required — so nothing in this phase ranks pilots against each other. Per-CMDR contributions remain readable in the attribution breakdown, gated by `contribution_visibility` exactly as the Phase 5 activity views already gate them (`FR-TEN-05/06`). Nothing below depended on the leaderboard.

**Done when:**
- For a tick with known pilot activity, the panel shows observed delta, the contributing actions, the explained score and the residual.
- A tick with no recorded activity shows the full delta as residual, labelled as unaccounted.
- A war is detected from faction states, tracked day by day, and marked resolved with a winner. *Amended (`D-30`):* detection is from the journal's own `Conflicts[]` array rather than from faction states. The array is already in the events we store — 933 entries across 277 corpus files — and it names both sides, their stakes and their won days. Faction states can say two factions are at war; only the array says they are at war *with each other*, which is the part a tracker cannot afford to guess. "Day by day" is per tick, since a tick is the BGS's own unit and a calendar day may hold none or two.
- No screen presents the explained score as a predicted influence percentage.
- A journal presence value diverging from EDDN for the same tick beyond tolerance is flagged for officer review rather than overwriting silently, and quarantining the CMDR removes their rows from attribution (`FR-ATR-10`).

*Note on the residual (`D-29`):* the architecture's `residual = observed_delta - normalise(explained_score)` subtracts an ordinal score from an influence value. `normalise` is therefore a **share** of the observed movement rather than a conversion into influence units — a saturating function of the score that is zero with no activity, zero when our activity points the other way, and never reaches one. The observed delta remains the only quantity in influence units.

---

## Phase 7 — Market (M)

`commodity`, `market_state`, `market_item`, `Market.json` upload, EDDN `commodity/3`, station page, commodity search, carrier flagging.

*Scope note (`D-31`):* EDDN `commodity/3` is now stored, which is what Phase 4 deferred to here. It stores **less** than a `Market.json` does, and unavoidably: the message carries no commodity id, no `SystemAddress` and no `StationType`, so an EDDN market lands only for a station the squadron has already docked at, for commodities a market file has already introduced. `outfitting/2` and `shipyard/2` stay subscribed and counted and unstored — `FR-MKT-07` is P2 and deferred past v1, so there is still no table for them and no page that would read one.

*Scope note (`FR-ING-17`):* Phase 2 asserted the non-localised-key invariant over the rows it produced and deferred the commodity form of it to "the phases that create those tables". That assertion lands here: an English and a non-English `Market.json` produce identical `commodity` and `market_item` rows, asserted by a fixture pair.

**Done when:**
- The supplied `Market.json` (`tests/fixtures/markets/Market.json`, `MarketID 4319465731`, 354 items) loads and renders with correct buy/sell/stock/demand.
- A newer snapshot replaces an older one; an older snapshot is rejected with a message.
- Carrier markets are stored, flagged, and absent from default views.
- Commodity search returns sellers and buyers across monitored systems with age shown.
- Nothing in the app transmits market data to any third party — asserted by an egress test.

---

## Phase 8 — Plugin and API (M)

EDMC plugin (tail, batch, spool, retry, token config), `/api/v1` read endpoints, OpenAPI, token management UI.

*Scope note:* the ingest endpoints are built alongside the read ones, because the plugin has nothing to post to without them — 05-API.md's whole read and ingest tables are implemented, and the **management** table is not (`D-34` for `/me/tokens`; the rest has a CSRF-protected page already and 06-PLAN's own scope line does not ask for it). The token management UI was shipped in Phase 1 with `FR-AUTH-08`, so what Phase 8 adds there is the bearer authentication that makes those tokens worth anything.

*Scope note (`D-33`):* "tail" is EDMC's job. The plugin consumes EDMC's own `journal_entry` callback rather than opening the journal a second time, and re-serialises each entry — safe because event dedup hashes canonical JSON rather than the original text. The plugin therefore filters nothing: the whitelist, the strip and the monitoring filter stay server-side (`D-07`), and a parser change never requires redeploying it.

*Verification note:* "a session's events appear within one batch interval" and "killing the server mid-session loses nothing" are deployment observations in their literal form. What is asserted automatically is the machinery that produces them, in three layers: the plugin's batching, spooling, backoff and `401` stop against a stub (`tests/test_plugin.py`, no EDMC and no network); the server's acceptance, idempotency and refusals (`tests/test_api_ingest.py`); and the seam between them, where the batch the plugin's own batcher closed is posted to the real endpoint and the real reply is handed back to the plugin's own classifier (`tests/test_plugin_integration.py`).

**Done when:**
- With the plugin installed, a session's events appear on the site within one batch interval without any manual upload.
- Killing the server mid-session loses nothing: the plugin spools and replays.
- Revoking a token stops ingestion immediately and the plugin reports it.
- A `read` token cannot ingest; an `ingest` token cannot read.

---

## Phase 9 — Hardening (M)

Retention purge with partition drops, reprocessing job, encrypted backup/restore runbook, rate limiting, CSP, metrics, `make seed`, maintenance mode, load test at 20 concurrent users.

*Scope note (`D-39`):* **rate limiting is deferred post-v1**; everything else in that list shipped. It is the one item here that no `FR-*` or `NFR-*` ever required - it appears in this sentence and nowhere else in the spec set - and "in scope because a plan line says so" is how a feature gets either quietly dropped or quietly over-built. The three things it could mean want different mechanisms and different keys, and choosing among them is a threat-model decision rather than an implementation one. CSP was already in place from `NFR-SEC-02`, so the only unmet part of this sentence is the deferred one.

**Done when:**
- `pg_dump` → fresh instance → identical page output, following the runbook only.
- Backups are encrypted at rest and the runbook covers restoring from an encrypted dump (`NFR-PRIV-04`).
- `make seed` produces a usable local dataset from empty in one command (`NFR-OPS-07`).
- Maintenance mode serves a read-only notice while a migration runs, and ingestion resumes from the plugin spool afterwards without loss. *Verification note:* the first clause is asserted directly - a read is served with the banner, a write gets `503` with `Retry-After`. The second, in its literal form, is a deployment observation like Phase 8's own spool criteria. What is asserted automatically is the seam the clause depends on: the server's **actual** reply to a refused ingest is handed to the plugin's **own** classifier, which must return `RETRY` rather than `REFUSED`. That is the whole mechanism - a `423` or `409` would be classified as a bad batch and dropped (`D-37`), and checked against the shipped classifier the two cannot drift apart.
- A parser change plus reprocess rebuilds derived rows from retained raw events, with `parser_version` bumped.
- Purging raw events records the boundary and the UI marks pre-boundary periods non-reprocessable.
- p95 system-page render < 500 ms with 200 monitored systems and 12 months of ticks. **Measured** (`scripts/seed.py --scale` then `scripts/loadtest.py`, `NFR-PERF-01`): 200 systems, 365 ticks, 286,525 observations, 20 concurrent users, 400 samples - **p95 326 ms**, p50 239 ms, p99 363 ms. The figure is a deployment observation and belongs to the host it was taken on; the harness checks the budget in its own exit code rather than as a pytest assertion, because a percentile measured on a CI runner describes the runner's neighbours and a flaky performance gate is one people learn to re-run until it passes.

  Two real defects had to be fixed to get there, both found by measuring and neither guessable from reading:

  - `edbgs.bgs.presence._latest_per_cell` took no filter, so every system page ran `DISTINCT ON` across the whole of `presence_observation` and discarded all but four rows - a sequential scan plus a 12 MB external merge sort, 255 ms, per render. Pushing the caller's predicate into the subquery lets the index that already existed do the work: 2.5 ms for the identical result. End to end, p95 1682 ms -> 326 ms.
  - the Phase 9 maintenance middleware (`NFR-OPS-07`) put a Redis probe on every request, and with Redis unreachable that cost a full connect timeout each time - a 25 ms page became 2.3 s and 20 concurrent users serialised into **45 s**. Failing open was already right; failing open *fast* needed short client timeouts, a two-second answer cache, single-flight so a cache miss cannot stampede, and a 100 ms ceiling on the probe. With Redis down the page is now 319 ms at p95.

---

## Deferred (post-v1)

Discord webhooks (`FR-BGS` alerts), colonisation tracking, expansion target suggestions, INF cap modelling, outfitting/shipyard, route planning, price history, email delivery for invitations, fitted (rather than ordinal) attribution weights, **request rate limiting** (`D-39`).

---

## Sequencing notes

- Phases 2 and 3 are the critical path; 4 can slip without blocking anything else.
- Phase 5 depends on Phase 2's context resolution being correct. Do not start missions before the reverse-order upload test passes.
- Phase 6 is worthless before Phase 5 — attribution without reliable ticks is noise.
- Phase 7 is independent of 4–6 and can be pulled forward if the market tool is wanted sooner.
- The parser's action mapping (`04 §Event mapping`) is now fixtured for everything except `CapShipBond` and `SellMicroResources` (`OQ-01`, answered). Missions, bounties, combat bonds, vouchers, crime, trade and exploration sales all appear in real journals. What is still missing is *negative* coverage: no Legacy journal for `FR-ING-15`'s rejection path, and no non-English journal for `FR-ING-17`'s fixture pair — both must be synthesised, and a synthesised fixture proves the code, not the game.
