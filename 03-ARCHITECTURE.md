# 03 — Architecture

## Stack

| Concern | Choice | Note |
|---|---|---|
| Language | Python 3.12 | `mypy --strict` |
| Web | FastAPI + Jinja2 + HTMX + Alpine.js | Server-rendered; HTMX for partial updates. No SPA build chain |
| Charts | Chart.js fed by a JSON endpoint | Rendered client-side from server-shaped series |
| DB | PostgreSQL 16 | JSONB for raw payloads, BRIN on time columns |
| ORM | SQLAlchemy 2.0 typed (`Mapped[...]`) + Alembic | No raw SQL except reporting views |
| Queue | Redis + `arq` | Async worker, cron for scheduled polls |
| Validation | Pydantic v2 discriminated unions | Journal events; unknown events fall through to a permissive base |
| ZMQ | `pyzmq` (asyncio) | EDDN subscriber |
| Auth | `argon2-cffi`, itsdangerous-signed session cookie | Bearer tokens for API |
| Deploy | Docker Compose | Home server first, VPS later, identical compose file |

## Processes

```mermaid
flowchart LR
  subgraph Clients
    B[Browser]
    P[EDMC plugin]
    T[API client]
  end
  subgraph Server
    PX[proxy / caddy - only published port]
    W[web / uvicorn]
    K[worker / arq]
    E[eddn / zmq subscriber]
  end
  DB[(PostgreSQL)]
  R[(Redis)]
  B --> PX
  P --> PX
  T --> PX
  PX --> W
  W --> R
  R --> K
  W --> DB
  K --> DB
  E --> DB
  K -->|2x daily poll| EDSM[(EDSM API)]
  E -->|subscribe| EDDN[(EDDN relay)]
```

- `web` — request handling, rendering, enqueueing. Never parses a journal inline.
- `worker` — journal/market parsing, EDSM polls, tick detection, attribution rollups, retention purges. Cron jobs live here.
- `eddn` — one asyncio loop: connect, decompress, validate, filter, write observations. Reconnects with backoff; a stalled connection (no message for `EDDN_STALL_SECONDS`, default 300) is torn down and re-established.

- `proxy` — Caddy. Terminates TLS, renews certificates, and is the only container publishing a port (`NFR-OPS-05`). `web`, `postgres` and `redis` are reachable only on the internal compose network.

Only `worker` and `eddn` write observation rows; `web` writes only user/config rows. This keeps write contention predictable.

**Startup order** (`D-27`). `web` owns the migration — `alembic upgrade head` runs in its
command, once, so two processes never race to apply the same revision. `worker` and `eddn`
start beside it and Compose gates them only on Postgres being *reachable*, which says
nothing about the schema being current. Both therefore call
`edbgs.schema_gate.wait_for_schema` before doing any work: it polls `alembic_version`
against the head revision in its own image, logs once if it has to wait, and raises with
both revisions named if the migration never lands. Without it, every deploy logged an
`UndefinedTableError` from the `run_at_startup` crons — harmless, self-correcting, and
exactly the kind of noise that teaches an operator to stop reading the log.

An **external** check (host cron, or a second machine) polls `/healthz` and alerts on stale EDDN or EDSM (`NFR-OPS-06`). It must be external: a monitor inside the same compose stack dies with it.

---

## Source precedence

Every observation row carries `source` and `observed_at`.

| Rank | Source | Trust | Freshness |
|---|---|---|---|
| 1 | `journal` (own pilots, upload or plugin) | highest — first-party, action detail | as uploaded |
| 2 | `eddn` | community submissions for our monitored systems | seconds |
| 3 | `edsm` | aggregated, may lag; used for backfill and history | twice daily |
| — | `inara` | **never fetched** | outbound links only (D-01) |

Resolution for a (system, faction, tick) cell: highest `observed_at` wins; on a tie, lower source rank wins. Losing observations are retained — the UI can mark a cell disputed (`FR-BGS-09`).

---

## Ingestion pipeline

One pipeline, three entry points. Every path produces the same `NormalisedEvent` stream.

```mermaid
flowchart TD
  U[Web upload] --> N
  PL[Plugin POST] --> N
  ED[EDDN message] --> N
  N[Normalise: one JSON object per event, with cmdr/fid/source]
  N --> D{Dedup by hash}
  D -->|seen| X[Drop, count]
  D -->|new| C[Resolve location context]
  C --> W{Whitelisted event?}
  W -->|no| X
  W -->|yes| M{System monitored?}
  M -->|no| L{Location event?}
  L -->|yes| CTX[Store thin timeline row only]
  L -->|no| X
  M -->|yes| S[Store raw event]
  S --> A[Derive: presences / activity / missions / market]
  A --> TK[Assign tick]
```

### Stage 1 — Normalise

Journal files are newline-delimited JSON. Per file: first line must be `Fileheader` (gives `part`); `Commander`/`LoadGame` give `FID`. For plugin batches the FID comes from the request and is verified against any `Commander` line present. For EDDN, `header.gameversion` is checked and the `message` block is used directly; the uploader id is used only for deduplication and is not stored against a CMDR.

### Stage 1b — Galaxy gate (Live vs Legacy)

The Live (4.x) and Legacy (3.8) clients report the **same `SystemAddress` for different BGS states**. A Legacy observation written into Live history is not a visible error — it is a wrong influence number with a plausible timestamp, and it will be averaged into charts and attribution forever.

Gate every event before dedup (`FR-ING-15`, D-13):

- **Journals:** `Fileheader.gameversion` / `build`. Reject the whole file if it is not Live, reporting the reason to the uploader.
- **EDDN:** `header.gameversion` and `header.gamebuild`. Drop non-Live messages; count them in metrics rather than logging each.
- **EDSM:** already Live-only, recorded as such.

`raw_event.game_version` and `presence_observation.game_version` store what produced the row, so a gate bug is recoverable by deleting a version rather than by guessing.

### Stage 1c — Localisation

A Ukrainian or otherwise non-English client emits `Name_Localised`, `LocalisedName`, `Category_Localised` alongside the symbol. Matching on the translated string silently fragments the data — the same commodity becomes two rows for two pilots.

Rule (`FR-ING-17`, D-14): match and key on `Name` symbols and numeric ids only; keep the localised string in a `*_localised` display column when it is worth showing. This applies to commodities, mission names, station services, states and government/allegiance strings.

### Stage 2 — Deduplication

- File level: `(fid, fileheader_timestamp, part)` → `journal_file`. A repeat upload short-circuits to per-event dedup rather than being rejected outright; partial files exist in the wild.
- Event level: `dedup_hash = sha256(fid | timestamp | event | canonical_json(payload))`, unique index. This makes re-uploads, plugin retries and overlapping EDDN messages all idempotent (`FR-ING-08`).

### Stage 3 — Location context (the critical part)

Most BGS-relevant events carry **no system**: `Bounty`, `RedeemVoucher`, `MissionCompleted`, `MissionFailed`, `MultiSellExplorationData`, `SellMicroResources`, `MarketSell`, `PayFines`. The system must be inferred from the pilot's position at that moment.

Position-bearing events: `Location`, `FSDJump`, `CarrierJump`, `Docked`, `SupercruiseExit`, `ApproachBody`.

Implementation: a per-CMDR timeline table `cmdr_location_history(cmdr_id, at, system_address, market_id)`. Context for any event is the row with the greatest `at <= event.timestamp` for that CMDR. This is **order-independent** — a file uploaded weeks later resolves correctly against timeline rows written earlier or later (`FR-ING-09`).

Consequence, and the one exception to "discard unmonitored": timeline rows are written for **every** position event, including unmonitored systems, because a jump through an unmonitored system determines the context of the events after it. They carry no payload — four columns only (`NFR-PRIV-02`).

If no timeline row precedes an event (first upload starts mid-session), the event is stored with `system_address = NULL` and `context_resolved = false`, and a later backfill pass re-resolves it.

### Stage 4 — Whitelist

Everything outside the whitelist in `04-DATA-MODEL §Event mapping` is dropped before storage — including `ReceiveText`, `Friends`, `Materials`, `Loadout`, `ShipLocker`, `Music`, `Cargo`, `Statistics`, credits in `LoadGame` (`FR-ING-11`, `NFR-PRIV-01`). `LoadGame` is kept only for FID/CMDR-name binding, with credits and ship fields stripped at parse time, before the row is constructed.

### Stage 5 — Monitoring filter

Effective monitored set = union of `monitored_system.system_address` across all squadrons, cached in Redis, invalidated on change (`FR-MON-05`). Non-location events resolving outside it are dropped (`FR-ING-10`).

Mission exception: a `MissionCompleted` is retained if **either** its resolved system **or** the origin system of the matching mission record is monitored — otherwise handing in a monitored-system mission elsewhere would silently vanish.

### Stage 6 — Derivation

Raw event → derived rows, tagged with `parser_version` so a parser fix can rebuild them from retained raw events (`FR-ING-14`):

- **Presences** from `Location`/`FSDJump`/`CarrierJump`/`Docked` `Factions[]` — influence, state, active/pending/recovering, happiness.
- **Stations** from `Docked`/`Location` — type, controlling faction, pads, services, economies, `is_carrier`.
- **Activity** from action events (mapping table in `04`).
- **Missions** from the mission lifecycle events.
- **Market** from `Market.json` uploads and EDDN `commodity/3`.

---

## Tick detection

The BGS tick is roughly daily and moves. Two signals (`FR-BGS-07`):

1. **Community tick API** — polled by the worker. Gives a timestamp with good precision.
2. **Inference from our own data** — a tick boundary is inferred when influence values for the same (system, faction) change across observations from several *independent* systems within a short window. A single system changing is not enough; NPC/BGS noise and mis-set clocks produce false positives.

A `tick` row records `detected_at`, `window_start`, `window_end`, `source` (`api` | `inferred` | `api_confirmed`), and `confidence`. When both agree within tolerance the tick is `api_confirmed` and confidence is high; when only inference fires the tick is provisional and every view built on it says so.

Activity and presence rows are assigned to the tick whose `[window_start, window_end)` contains their timestamp. Assignment is **recomputed** when a tick's window is later corrected — so tick assignment is a nullable FK plus a background reconciler, not something written once at ingest.

Edge cases to handle explicitly: no tick for > 36 h (Frontier maintenance), two ticks in one day, and a tick landing inside an upload's time span.

---

## Attribution model

Deliberately modest. Journals cannot reveal causation; they reveal *our* contributions and let everything else be named as unknown (`FR-ATR-07/08`).

For each (tick, system, faction):

```
observed_delta   = influence(tick) - influence(previous_tick)
explained_score  = Σ over our pilots' activity rows in that tick:
                   weight(activity_type) * magnitude * direction
residual         = observed_delta - normalise(explained_score)
```

- `weight` is an **ordinal** table (config, not learned), e.g. mission completion > bounty redemption > cartographics > trade profit. It ranks contributions; it is never displayed as a predicted percentage.
- `direction` is `+1` for the beneficiary faction and `-1` for the harmed faction (mission failures, murders, fines).
- `residual` is presented as "activity we cannot account for" — other squadrons, solo players, NPC drift.

Presentation rule: show observed delta as fact, our recorded actions as fact, and the explained/residual split as an interpretation, labelled as such. If a future version fits weights to observed history, that fitted model gets its own version column and never overwrites the ordinal baseline.

---

## Retention and reprocessing

| Data | Retention |
|---|---|
| `raw_event` payloads | configurable, default 180 days; admin-purgeable (`FR-ING-12`) |
| `cmdr_location_history` | same as raw events |
| Derived presences, activity, ticks, attribution | forever (`FR-BGS`, requirement: forever) |
| Missions | resolved: forever; unresolved: until `expires_at + 10 days` then `expired` (`FR-ATR-05`) |
| Market state | latest snapshot only (`FR-MKT-02`) |
| Audit log | forever |

Purging raw events limits how far back a reparse can rebuild. The purge job states this in its confirmation, and records the purge boundary so the UI can show which periods are no longer reprocessable.

## Invalidation (`FR-ING-16`, D-15)

Reprocessing rebuilds derived rows *from the same raw events*, so it cannot undo data that should never have entered: a journal belonging to someone else, a hand-edited file, or a batch written by a parser bug whose output outlived the fix. Editing records directly is worse — it destroys provenance and makes every later number unauditable.

The escape hatch is invalidating the **source**:

1. Admin invalidates a `journal_file` (or plugin batch) with a reason. `invalidated_at`, `invalidated_by`, `invalidation_reason` are set; the row is kept.
2. All `raw_event` rows with that `journal_file_id` are marked invalid and excluded from every query and from reprocessing.
3. Derived rows tracing to them — presences, activity, mission transitions, market states — are deleted.
4. Ticks touched by the removal are re-resolved and their attribution re-rolled.
5. Presences that lose their only source fall back to the next-best observation by precedence; a station's market state falls back to nothing and shows as unknown rather than stale.
6. The whole operation is audited.

A CMDR may also be **quarantined**: new submissions are accepted and stored but excluded from derived data until an admin clears the flag. This is the response to a suspected edited journal (`FR-ATR-10`) — it stops the bleeding without destroying evidence.

---

## Failure modes

| Failure | Behaviour |
|---|---|
| EDDN relay down or stalled | Subscriber reconnects with backoff; `/healthz` reports connection age; ingestion continues via uploads |
| EDSM unreachable | Poll retried with backoff; last successful poll time surfaced per system |
| Community tick API down | Fall back to inferred ticks, marked provisional |
| Malformed journal line | Line skipped and counted; file continues (`FR-ING-13`) |
| Unknown journal event | Counted, logged once per event name per run; never fatal |
| Worker crash mid-file | Job retried; per-event dedup makes replay safe |
| Clock skew in a client journal | Events far in the future (> 1 h ahead) are flagged and excluded from tick assignment |
| Legacy-client journal or EDDN message | Rejected at the galaxy gate, counted; the uploader is told why their file was refused |
| Silent staleness (EDDN reconnecting into nothing, EDSM erroring for weeks) | External `/healthz` check alerts on last-message age; pages continue rendering with visible staleness marks |
| Edited or foreign journal detected | CMDR quarantined; submissions retained but excluded from derived data pending review |
