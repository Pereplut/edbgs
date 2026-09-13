# 01 — Requirements

Requirement IDs are stable. Never renumber; mark superseded items `[SUPERSEDED by FR-XXX-NN]`.

Priority: **P1** = v1 must-have, **P2** = v1 if time allows, **P3** = post-v1.

---

## FR-AUTH — Identity and access

| ID | P | Requirement |
|---|---|---|
| FR-AUTH-01 | P1 | Registration is invite-only. No public sign-up endpoint exists |
| FR-AUTH-02 | P1 | An invitation is squadron-scoped, single-use, expiring (default **24 hours**), and carries the role to grant. *Amended:* the original default was 7 days; 24 hours comes from the answer to `OQ-04` in `07-OPEN-QUESTIONS.md`. Single-use means acceptance — the account being created — consumes the link, independently of the clock |
| FR-AUTH-03 | P1 | A user authenticates with email + password (Argon2id), session in a signed, `HttpOnly`, `SameSite=Lax` cookie |
| FR-AUTH-04 | P1 | A user may change their own password; doing so invalidates all other sessions |
| FR-AUTH-05 | P1 | A user binds 1..n CMDRs. A CMDR is identified by `FID`; the display name is refreshed from journals |
| FR-AUTH-06 | P1 | A CMDR binds to exactly one user. Attempting to bind a claimed FID fails and is written to the audit log |
| FR-AUTH-07 | P1 | A user may belong to several squadrons, with an independent role in each |
| FR-AUTH-08 | P1 | API tokens are per-user, named, scoped, hashed at rest, shown once, revocable, with `last_used_at` |
| FR-AUTH-09 | P1 | Every privileged action is written to an append-only audit log: actor, squadron, action, target, before/after, IP, timestamp |
| FR-AUTH-10 | P2 | Rate limiting on login (per IP and per account) with exponential backoff |

### Role model

Roles are **per squadron**, except `admin` which is global. Ranked: `pilot` < `officer` < `admiral` < `admin`.

| Capability | Pilot | Officer | Admiral | Admin |
|---|:--:|:--:|:--:|:--:|
| View monitored systems, factions, market data of own squadrons | ✅ | ✅ | ✅ | ✅ |
| Upload journals / `Market.json` | ✅ | ✅ | ✅ | ✅ |
| Manage own password, own CMDR bindings, own API tokens | ✅ | ✅ | ✅ | ✅ |
| View per-CMDR contribution breakdown | per squadron setting | ✅ | ✅ | ✅ |
| Add / remove monitored systems | ❌ | ✅ | ✅ | ✅ |
| Create invitations for role `pilot` | ❌ | ✅ | ✅ | ✅ |
| Block / unblock a `pilot` membership in own squadron | ❌ | ✅ | ✅ | ✅ |
| Set squadron home faction and squadron settings | ❌ | ✅ | ✅ | ✅ |
| Promote pilot ↔ officer within own squadron | ❌ | ❌ | ✅ | ✅ |
| Create / delete squadrons | ❌ | ❌ | ✅ | ✅ |
| Invite at role `officer` | ❌ | ❌ | ✅ | ✅ |
| Assign / revoke `admiral` | ❌ | ❌ | ❌ | ✅ |
| Disable a user account globally | ❌ | ❌ | ❌ | ✅ |
| View audit log | own actions | own squadron | own squadron | all |
| Trigger reprocessing, purge raw events, manage global settings | ❌ | ❌ | ❌ | ✅ |

Rules:
- An officer/admiral acts only within squadrons where they hold that role.
- Blocking suspends a **membership**, not an account. A blocked member loses read access to that squadron; uploads already ingested are retained.
- Deleting a squadron soft-deletes it and its monitoring list. Shared galaxy data (systems, factions, stations, presences) is never deleted with a squadron.

---

## FR-TEN — Tenancy

| ID | P | Requirement |
|---|---|---|
| FR-TEN-01 | P1 | Squadron-scoped tables carry `squadron_id`; galaxy-reference and observation tables are global and shared |
| FR-TEN-02 | P1 | Every read of scoped data is filtered by the caller's squadron memberships at the query layer, not in templates |
| FR-TEN-03 | P1 | A squadron has one home faction and an optional list of allied/hostile factions used for us-vs-them framing |
| FR-TEN-04 | P1 | A system may be monitored by several squadrons; it is ingested once and read by each |
| FR-TEN-05 | P1 | Per-CMDR activity is visible only to members of squadrons the CMDR's owner belongs to, subject to `contribution_visibility` |
| FR-TEN-06 | P1 | Squadron setting `contribution_visibility` ∈ {`aggregate_only`, `officers`, `members`}, default `officers` |

---

## FR-MON — Monitoring list

| ID | P | Requirement |
|---|---|---|
| FR-MON-01 | P1 | An officer adds a system by name or `SystemAddress`, resolved against EDSM before it is accepted |
| FR-MON-02 | P1 | Adding a system triggers an EDSM backfill of faction influence/state history |
| FR-MON-03 | P1 | Removing a system stops ingestion but retains all previously collected data |
| FR-MON-04 | P1 | A monitored system carries optional `priority` and free-text `note` |
| FR-MON-05 | P1 | The effective ingest filter is the union of monitored systems across all squadrons |
| FR-MON-06 | P2 | Target: 200 monitored systems per deployment without degradation |

---

## FR-ING — Ingestion

| ID | P | Requirement |
|---|---|---|
| FR-ING-01 | P1 | Web upload accepts multi-select journal files, `<= 4 MB` each (configurable), `<= 50 MB` per request |
| FR-ING-02 | P1 | An oversized or malformed file is rejected individually with a specific reason; other files in the batch still process |
| FR-ING-03 | P1 | `Market.json` is accepted through the same upload form and routed by filename/`event` |
| FR-ING-04 | P1 | Upload returns a job id immediately; the client polls status (`queued`/`running`/`done`/`failed`) with counts and per-file errors |
| FR-ING-05 | P1 | The EDMC plugin POSTs new journal lines with an API token to the same pipeline |
| FR-ING-06 | P1 | The EDDN subscriber consumes `journal/1`, `commodity/3`, `outfitting/2`, `shipyard/2`; test/beta schemas are ignored |
| FR-ING-07 | P1 | EDSM `api-system-v1/factions` is polled twice daily for every monitored system, plus on demand after FR-MON-02 |
| FR-ING-08 | P1 | Ingestion is idempotent. File key `(fid, fileheader_timestamp, part)`; event key `(fid, timestamp, event, payload_hash)` |
| FR-ING-09 | P1 | Uploads may arrive out of chronological order; correctness must not depend on upload order |
| FR-ING-10 | P1 | Events resolving to unmonitored systems are discarded, except location events retained as timeline context (see NFR-PRIV-02 and 03-ARCHITECTURE §Filtering) |
| FR-ING-11 | P1 | Non-BGS, non-market events are stripped at ingest and never persisted (see NFR-PRIV-01) |
| FR-ING-12 | P1 | Raw retained lines are stored as JSONB and are purgeable by an admin job older than N days (default 180) |
| FR-ING-13 | P1 | Unknown or new journal events do not abort a file; they are counted and logged |
| FR-ING-14 | P2 | An admin can reprocess stored raw events after a parser change; derived rows carry `parser_version` |
| FR-ING-15 | P1 | Only **Live** galaxy data is ingested. Legacy (3.8) journals and EDDN messages are rejected on `gameversion`/`gamebuild`; every stored observation and raw event records the client version it came from |
| FR-ING-16 | P1 | An admin can invalidate a `journal_file` or a plugin batch; derived rows tracing to it are removed and affected ticks re-rolled. A CMDR can be quarantined, suspending ingestion of their submissions without deleting history |
| FR-ING-17 | P1 | Non-English clients emit `*_Localised` fields. All matching and storage keys use symbols and numeric IDs (`$platinum_name;`, `128049152`); localised strings are display text only and are never used as keys or in lookups |

---

## FR-BGS — BGS tracking

Ranked by the priority given in the requirements interview.

| ID | P | Requirement |
|---|---|---|
| FR-BGS-01 | P1 | **Influence trend per faction per system**, as a time series bucketed by tick, with source and observation age |
| FR-BGS-02 | P1 | **Conflict tracking**: war / civil war / election, participants, daily score (won/lost days), stake if known, start and resolution |
| FR-BGS-03 | P1 | **States**: active, pending, recovering, with trend, per faction per tick |
| FR-BGS-04 | P2 | **Expansion signalling**: flag a faction crossing the expansion threshold; list candidate target systems |
| FR-BGS-05 | P2 | **INF cap indication**: flag when a faction's influence is at/near the practical ceiling given system faction count |
| FR-BGS-06 | P2 | **Security** and happiness tracked per system/faction |
| FR-BGS-07 | P1 | Tick detection from a community tick API, cross-checked against influence changes observed in player data; each tick records `source` and `confidence` |
| FR-BGS-08 | P1 | Every observation is stored with `observed_at` and `source`; the resolved per-tick value follows source precedence (D-02) |
| FR-BGS-09 | P1 | Conflicting observations within a tick are retained; the UI can show that a value is disputed |

---

## FR-ATR — Activity and attribution

| ID | P | Requirement |
|---|---|---|
| FR-ATR-01 | P1 | Pilot actions are extracted into normalised activity rows: type, magnitude, beneficiary faction, harmed faction, system, tick |
| FR-ATR-02 | P1 | Missions are tracked as records keyed `(fid, mission_id)` with states `accepted`/`completed`/`failed`/`abandoned`/`expired`, surviving across uploads and files |
| FR-ATR-03 | P1 | A mission's influence effect is attributed at the **completion** timestamp, to the tick containing it |
| FR-ATR-04 | P1 | `MissionCompleted.FactionEffects[]` is the primary influence signal; mission-type heuristics are a fallback only when it is absent |
| FR-ATR-05 | P1 | Unresolved missions are retained until `expires_at + 10 days`, or `accepted_at + 10 days` when no expiry is known, then marked `expired` |
| FR-ATR-06 | P1 | A `MissionCompleted` whose `MissionAccepted` was never uploaded is still recorded, with `origin_unknown = true` |
| FR-ATR-07 | P1 | Per tick, per (system, faction): observed influence delta, an explained score from our pilots' activity, and a **residual** flagged as third-party/NPC |
| FR-ATR-08 | P1 | The explained score is ordinal and directional, never presented as a predicted influence percentage |
| FR-ATR-09 | — | ~~Contribution leaderboards per squadron, per tick range, subject to `contribution_visibility`~~ **Withdrawn from v1** by the answer to `OQ-09` (`D-28`): no leaderboard is required. The ID is retained and never reused. Per-CMDR contributions are still readable in the attribution breakdown and the activity views under `contribution_visibility` (`FR-TEN-05/06`) — what is withdrawn is the ranking surface, not the visibility rule |
| FR-ATR-10 | P2 | Journals are user-editable and unverifiable. Presence observations from our own pilots are cross-checked against EDDN for the same tick; divergence beyond tolerance flags the submission for officer review rather than silently overwriting |

---

## FR-MKT — Market and trading

Trading is explicitly a complementary tool. The "monitored systems only" rule applies.

| ID | P | Requirement |
|---|---|---|
| FR-MKT-01 | P1 | `Market.json` upload updates the current market state of a station: buy/sell price, mean, stock, demand, brackets, producer/consumer flags |
| FR-MKT-02 | P1 | Only the **latest** snapshot per station is retained, with `captured_at`, `source` and derived age |
| FR-MKT-03 | P1 | Fleet carrier markets are ingested but flagged `is_carrier`, and excluded from default views and all BGS calculations |
| FR-MKT-04 | P1 | A station page lists the full commodity table with staleness shown per station |
| FR-MKT-05 | P1 | Commodity search across monitored systems: who buys / who sells, price, stock or demand, distance to star, pad size, age |
| FR-MKT-06 | P1 | Market data submitted to this server is never forwarded to EDDN, Inara or any third party |
| FR-MKT-07 | P2 | Outfitting and shipyard availability per station |
| FR-MKT-08 | P3 | Route suggestions between monitored systems |

---

## FR-UI — Web interface

| ID | P | Requirement |
|---|---|---|
| FR-UI-01 | P1 | **System page**: header (population, allegiance, government, security, economies, controlling faction), faction table with influence, delta since last tick, states, happiness; station list; recent squadron activity; influence chart |
| FR-UI-02 | P1 | **Monitored systems page**: all systems for the selected squadron, sortable and filterable by home-faction influence, delta, state, conflict, last update age, priority |
| FR-UI-03 | P1 | **Faction page**: every monitored system where the faction is present, its influence and rank in each, sortable — the analogue of the Inara minor-faction view |
| FR-UI-04 | P1 | Home faction is visually distinguished everywhere; opposition factions are framed relative to it |
| FR-UI-05 | P1 | Every data point shows its age and source; stale data (> 2 ticks) is visually marked |
| FR-UI-06 | P1 | Upload page with per-file progress and per-file result |
| FR-UI-07 | P1 | Squadron admin pages: members, roles, invitations, monitored systems, settings |
| FR-UI-08 | P1 | Outbound Inara links from system and faction pages (`inara.cz/elite/starsystem/?search=<SystemAddress>`, `inara.cz/elite/minorfaction/?search=<name>`) |
| FR-UI-09 | P2 | Tick view: what changed across all monitored systems in one tick |
| FR-UI-10 | P2 | Squadron switcher for multi-squadron users |

---

## FR-API — Machine interface

| ID | P | Requirement |
|---|---|---|
| FR-API-01 | P1 | Read API over monitored systems, factions, presences, activity and market, authenticated by bearer token |
| FR-API-02 | P1 | Ingest API for the EDMC plugin |
| FR-API-03 | P1 | Token scopes: `read`, `ingest`. Tokens inherit the owner's squadron memberships and role |
| FR-API-04 | P1 | OpenAPI schema published at `/api/v1/openapi.json` |

---

## NFR — Non-functional

| ID | P | Requirement |
|---|---|---|
| NFR-PERF-01 | P1 | 20 concurrent users; p95 page render < 500 ms for a system page with 12 months of history |
| NFR-PERF-02 | P1 | A 4 MB journal file parses in < 10 s on the target host |
| NFR-PERF-03 | P1 | The EDDN subscriber keeps up with the live relay while filtering 200 monitored systems |
| NFR-PRIV-01 | P1 | Only whitelisted BGS/market events are persisted. Credits, loadouts, materials, chat (`ReceiveText`), friends and passenger details are dropped before storage |
| NFR-PRIV-02 | P1 | Location events for unmonitored systems are stored as `(cmdr, timestamp, system_address, market_id)` only — no payload |
| NFR-PRIV-03 | P1 | A user can export and delete their own CMDR data; deletion anonymises activity rows rather than destroying tick aggregates |
| NFR-PRIV-04 | P1 | GDPR posture: a privacy notice is shown and acknowledged at invitation acceptance (what is stored, why, for how long, how to export or erase); the retention period is stated in the notice and enforced by the purge job; database backups are encrypted at rest, since they contain personal data |
| NFR-SEC-01 | P1 | Passwords Argon2id; tokens stored as SHA-256 hashes; no secret ever logged |
| NFR-SEC-02 | P1 | CSRF protection on all state-changing form posts; strict CSP; HTTPS only, HSTS on |
| NFR-SEC-03 | P1 | Uploaded content is treated as untrusted data: size-capped, line-capped, never `eval`-ed, never rendered unescaped |
| NFR-OPS-01 | P1 | Docker Compose deployment; runs on a home server first, VPS later, unchanged |
| NFR-OPS-02 | P1 | Manual backup: one documented `pg_dump` command restoring to a working instance |
| NFR-OPS-03 | P1 | Structured JSON logs; `/healthz` reporting DB, Redis, EDDN connection age and last EDSM poll |
| NFR-OPS-04 | P2 | Prometheus metrics: events ingested, parse failures, EDDN lag, queue depth |
| NFR-OPS-05 | P1 | A reverse proxy (Caddy) terminates TLS and is the only container publishing a port; certificates renew automatically. No application port is reachable from outside the host |
| NFR-OPS-06 | P1 | An external check polls `/healthz` on a schedule and alerts **to a Discord webhook** (`OQ-10`) when EDDN's last-message age exceeds 1 h, the last EDSM poll is older than 18 h, or queue depth exceeds a threshold. Silent staleness must not be the discovery mechanism. The check posts to any URL that accepts a POST body, so the channel is deployment configuration; Discord is the one the deployment uses |
| NFR-OPS-07 | P2 | `make seed` creates a synthetic squadron, systems, factions and several ticks for local development; a documented read-only maintenance mode covers migrations |
| NFR-QUAL-01 | P1 | `mypy --strict` clean; `ruff` clean; no untyped public function |
| NFR-QUAL-02 | P1 | Parser unit tests fixtured on real journal files, including files with no BGS activity |
| NFR-QUAL-03 | P1 | All datetimes are timezone-aware UTC; naive datetimes are a test failure |
