# 00 — Overview

**Project codename:** `edbgs` — the repository, the Python package, the Compose project and the `EDBGS_` settings prefix
**Project name:** **Sich** — what the software calls itself to the people using it (answer to `OQ-08`). Held once, as `edbgs.PROJECT_NAME`, and injected into every template
**Purpose:** a private, multi-squadron web tool for tracking Elite: Dangerous Background Simulation (BGS) state and market data for a *selected* set of star systems, fed by player journals, EDDN and EDSM.

Not a public Inara clone. Access is invite-only, data is squadron-scoped, and nothing is published outward.

---

## Glossary

| Term | Meaning |
|---|---|
| BGS | Background Simulation — the faction influence/state engine of the game |
| Tick | The (roughly daily, irregular) moment the BGS recalculates influence and states |
| CMDR | An in-game commander. Identified by `FID` (stable) and `Name` (mutable) |
| FID | Frontier ID, e.g. `F2899320`. Appears in `Commander` / `LoadGame` journal events |
| SystemAddress | 64-bit stable system identifier. **Primary key for systems** — names are not unique or stable |
| MarketID | 64-bit stable station/carrier identifier. **Primary key for stations** |
| Minor faction | A BGS faction present in one or more systems |
| Home faction | The squadron's own faction. Per squadron, not global |
| Presence | A (system, faction) pair with an influence value and states |
| Monitored system | A system a squadron has explicitly added; only these are ingested |
| Squadron | Tenant boundary. Users may belong to several |
| Journal | `Journal.<timestamp>.<part>.log`, newline-delimited JSON written by the game |
| EDDN | Elite Dangerous Data Network — community ZeroMQ relay of player-submitted events |
| EDSM | Elite Dangerous Star Map — community API, provides faction influence/state history |
| Attribution | Mapping an observed influence delta to the pilot actions that plausibly caused it |
| Residual | Observed delta minus what our own pilots' recorded actions explain |

---

## Decision log

| ID | Decision | Rationale |
|---|---|---|
| D-01 | **No Inara scraping.** Inara is used for outbound deep links only | Inara's terms forbid automated collection without permission; its public API is write-oriented and exposes no BGS reads |
| D-02 | Data sources ranked: journals > EDDN > EDSM | Journals are first-party and carry action detail; EDDN is near-real-time community coverage; EDSM provides history/backfill |
| D-03 | `SystemAddress` / `MarketID` are primary keys, never names | Names are duplicated across the galaxy and are renamed by Frontier |
| D-04 | Multi-tenant from day one (`squadron_id` on scoped tables) | Retrofitting tenancy is a rewrite |
| D-05 | Stack: FastAPI + Jinja2 + HTMX, PostgreSQL 16, Redis + arq | One language, one deployable set, no SPA build chain; single maintainer |
| D-06 | Three processes: `web`, `worker`, `eddn` | The EDDN subscriber is a long-lived socket loop; parsing must not block requests |
| D-07 | Single parser, three entry points (upload, plugin, EDDN) | Parser fixes never require redeploying the client plugin |
| D-08 | Raw journal lines stored, derived rows carry `parser_version` | Enables full reprocessing after parser changes |
| D-09 | Only monitored systems are ingested; location events are the exception | Storage discipline vs. the need for timeline context (see 03) |
| D-10 | Market: latest snapshot + age only | Explicit requirement; schema still allows history to be added additively |
| D-11 | Colonisation and Discord notifications deferred | Out of v1 scope by decision |
| D-12 | All timestamps stored and displayed in UTC | Game time is UTC; avoids tick-boundary ambiguity |
| D-13 | **Live galaxy only.** Legacy (3.8) journals and EDDN messages are rejected | Live and Legacy are separate BGS states sharing the same `SystemAddress`; mixing them corrupts influence history invisibly |
| D-14 | Symbols and numeric IDs are keys; `*_Localised` strings are display only | Non-English clients translate commodity, mission and service names |
| D-15 | Bad data is removed by **invalidating a source**, not by editing records | Reprocessing rebuilds from the same raw events and cannot undo a bad submission; provenance must stay intact |
| D-16 | TLS terminates at a reverse proxy in the compose file | The app never handles certificates; one exposed port on a home server |
| D-17 | The session cookie carries a `session_epoch` counter, held on `user` | `FR-AUTH-04` requires a password change to end every *other* session. A stateless signed cookie has nothing to revoke; comparing an epoch does it with no server-side session store, and the session that made the change is simply re-issued at the new epoch (Phase 1) |
| D-18 | `audit_log` is made append-only by a database trigger, not only by a grant | 04-DATA-MODEL.md says "no UPDATE/DELETE grant", which depends on how a deployment provisions roles — and the application connects as the owner. A trigger enforces the property wherever the schema goes, and makes it testable (Phase 1) |
| D-19 | An event that cannot yet be placed is **stored unresolved**, and the monitoring filter is applied later by the backfill | 03-ARCHITECTURE.md Stage 3 requires unplaceable events to be kept for a later pass, and Stage 5 requires unmonitored events to be dropped. The two collide for an event whose system is not yet knowable: dropping it makes reverse-order uploads lose data, so it is stored and the filter is deferred to `backfill_unresolved`, which places it or deletes it (Phase 2) |
| D-20 | Identity events (`Fileheader`, `Commander`, `LoadGame`, `SquadronStartup`) are never located and never filtered | They carry no system, so resolving one against the timeline gives it whatever system the commander happened to be in — which depends on upload order, the very thing the timeline exists to remove. Filtering them out instead would discard the `FID` binding the file depends on (Phase 2) |
| D-21 | `RedeemVoucher` influence is attributed to the **redeeming station's faction**, not to the `Factions[]` named in the event | The event lists the factions that *issued* the vouchers; the BGS effect lands with the faction controlling the station where they were cashed in. The event cannot say that, so the beneficiary is resolved from the commander's position at that timestamp — `cmdr_location_history` gives the `MarketID`, `station` gives its controlling faction. `Factions[]` is retained in the raw payload as the issuing detail |
| D-22 | A mission's influence change is stored as a **signed integer**, taken from `Influence[].Trend` and the length of the plus-run | Supersedes `mission_effect.trend enum(up, down)` + `influence_marker text`. `'++'` with `UpGood` is `+2`; `'+'` with `DownBad` is `-1`. The sign comes from the `Up`/`Down` half only — `DownGood` is still a fall. Critically the trend must be read from `Influence[]` and **not** from `Effects[]`: they disagree in 60 corpus entries, and a `FactionEffects[]` entry can carry `Influence[]` with no `Effects[]` at all, so signing from `Effects[]` drops the change entirely |
| D-23 | EDSM "backfill" seeds the **present** state, not a history series | `FR-MON-02` and `UC-04` step 5 say a backfill writes "historical influence/state observations". EDSM's `api-system-v1/factions` returns each faction's *current* presence with its own `lastUpdate`; it is not a history feed. The backfill therefore stamps observations with EDSM's timestamp rather than ours and seeds the present, which is what makes a newly added system's page useful immediately. Anything genuinely historical would need a source that does not exist (Phase 3) |
| D-24 | `/healthz` reports subsystem ages but never scores them | A subscriber that has not yet had its first message, or a deployment whose first EDSM poll has not come round, is starting up rather than broken. An endpoint that goes red on every deploy trains whoever watches it to ignore the alert, so `worker`, `eddn` and `edsm` are published outside `checks` and the external check (`NFR-OPS-06`) applies the thresholds — which is the check's job (Phase 4) |
| D-25 | Tick windows are enforced non-overlapping by an exclusion constraint, not by application code | 04-DATA-MODEL.md states "no overlapping windows" as a constraint on `tick`. A check constraint cannot express "no *other* row overlaps", and doing it in application code makes a race between two detectors a silent ambiguity in every activity row bucketed afterwards. Needs the `btree_gist` extension (Phase 5) |
| D-26 | The community tick API is **not implemented**; ticks are inferred and marked provisional | `FR-BGS-07` names two signals and `OQ-02` — which API, and is it reachable — is still open. Guessing at an endpoint would be worse than leaving it empty: a wrong URL fails loudly, but a *plausible* one returning another project's notion of a tick would write confident, wrong boundaries into influence history. `fetch_api_tick` raises with the question's id, and `promote_to_confirmed` is ready for the answer (Phase 5) |
| D-28 | **`FR-ATR-09` (contribution leaderboards) is withdrawn from v1**; Phase 6 ships attribution with no pilot-ranking surface | The answer to `OQ-09` is that no leaderboard is required. Withdrawing the requirement rather than building an unranked version of it is the honest reading: a "leaderboard showing squadron totals" is the attribution panel, which already exists in Phase 6, so a second surface would only duplicate it. The ID is retained and marked withdrawn (IDs are stable and never reused) because `06-PLAN.md` and `07-OPEN-QUESTIONS.md` both reason about it. This also dissolves the trust problem `OQ-09` raised — journals stay unverifiable, but with no ranking there is no incentive to inflate one, and `FR-ATR-10`'s divergence flag remains as the guard (Phase 6) |
| D-30 | **Conflicts are read from the journal's `Conflicts[]` array, not inferred from faction states**, and `resolved` is our symbol for the game's empty `Status` | 06-PLAN.md says a war is "detected from faction states". The array is strictly better and is already in the data we store: 933 entries across 277 corpus files, naming both sides, both stakes and both won-day counts. State lists can say two factions are at war; only the array says they are at war *with each other*, and in a system where three factions carry a war state the pairing would otherwise be guessed. The game writes `Status` as `pending`, `active` or `""` — the empty string means the conflict is over (59 of the 110 empty-status entries carry a 4-0 score), so `resolved` is a symbol of ours and is never read from a journal. A conflict is also resolved by *absence* from a later observation of its own system, because the array is the complete list for that moment (Phase 6) |
| D-29 | **`normalise(explained_score)` is a saturating share of the observed movement, not a conversion into influence** | 03-ARCHITECTURE.md gives `residual = observed_delta - normalise(explained_score)`, but the two quantities have no common unit: the delta is influence, the score is ordinal. A "this many points equal this much influence" constant would be exactly the prediction `FR-ATR-08` and domain rule 8 forbid. Instead the score maps to a share `s / (s + k)` of the movement that was *actually observed* — 0 with no activity, approaching but never reaching 1, and 0 whenever our activity points the opposite way to the movement. The delta stays the only quantity in influence units and the residual is a part of it, which is what makes the architecture's "explained/residual split as an interpretation, labelled as such" honest rather than decorative. `k` (`HALF_CLAIM_SCORE`) is the single hand-set constant `AS-12` anticipates, and `model_version` records the (weights, scales, k) triple on every row (Phase 6) |
| D-27 | `worker` and `eddn` block on the schema reaching head before doing any work | `web` owns `alembic upgrade head` and the other two start beside it, gated only on Postgres being *reachable* — which says nothing about the schema. Several crons carry `run_at_startup=True`, so every deploy produced an `UndefinedTableError` traceback that was transient and therefore ignorable, which is the property that makes a log stop being read. `edbgs.schema_gate.wait_for_schema` waits, logs once, and raises with both revisions named if the migration never lands (Phase 5) |
| D-31 | **EDDN market data is resolved through `MarketID` and a normalised commodity symbol, and skipped when either is unknown** | `commodity/3` is not a `Market.json` with different capitalisation: it carries **no numeric commodity id**, **no `SystemAddress`** and **no `StationType`**. Each absence forces a decision. (1) `commodity.id` *is* the game id, so an EDDN line can only be stored for a commodity a `Market.json` has already introduced; the two spellings (`$platinum_name;` and `platinum`) are joined by stripping the game's own decoration, which is a symbol-to-symbol mapping and therefore still safe under domain rule 11 — matching `Name_Localised` would not be. Unknown symbols are counted and skipped, and stop being unknown the moment anyone uploads a market file, since one carries the whole commodity list (the sample has 354). (2) The monitoring filter cannot be applied to the message, so it is applied to the *station*, resolved from `marketId` — a key, not a name. (3) `is_carrier` cannot be read from the message, and a market whose carrier status is unknown must not be stored as `false`: `FR-MKT-03` keeps carriers out of default views, so a guess would put one in front of every pilot. An EDDN market for a station we have never docked at is therefore refused rather than invented. The net effect is that EDDN fills in prices for stations the squadron already knows, which is `UC-14` applied to markets. `is_producer`/`is_consumer` stay `False` for EDDN rows and the station page omits the column rather than rendering an absence as a fact (Phase 7) |

---

## Document set

| File | Contents |
|---|---|
| `00-OVERVIEW.md` | This file — glossary, decision log |
| `01-REQUIREMENTS.md` | `FR-*` functional, `NFR-*` non-functional, role/permission matrix |
| `02-USE-CASES.md` | `UC-*` use cases per role |
| `03-ARCHITECTURE.md` | Processes, ingestion pipeline, source precedence, tick detection, attribution |
| `04-DATA-MODEL.md` | ERD, table definitions, journal-event → table mapping |
| `05-API.md` | HTTP surface, auth, error model |
| `06-PLAN.md` | Phases with acceptance criteria |
| `07-OPEN-QUESTIONS.md` | Unresolved items and assumptions taken |
| `CLAUDE.md` | Working conventions for code generation against this spec |
