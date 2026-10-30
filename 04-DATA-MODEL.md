# 04 — Data model

Conventions: surrogate `id BIGINT GENERATED ALWAYS AS IDENTITY` unless a game-supplied key is stable (`system_address`, `market_id`). All timestamps `TIMESTAMPTZ`, UTC. Soft delete via `deleted_at` where noted.

---

## ERD (core)

```mermaid
erDiagram
  USER ||--o{ USER_CMDR : binds
  CMDR ||--|| USER_CMDR : bound
  USER ||--o{ MEMBERSHIP : has
  SQUADRON ||--o{ MEMBERSHIP : has
  SQUADRON ||--o{ MONITORED_SYSTEM : monitors
  SQUADRON ||--o{ SQUADRON_FACTION : relates
  STAR_SYSTEM ||--o{ MONITORED_SYSTEM : listed
  STAR_SYSTEM ||--o{ STATION : contains
  STAR_SYSTEM ||--o{ PRESENCE_OBSERVATION : observed
  FACTION ||--o{ PRESENCE_OBSERVATION : of
  FACTION ||--o{ SQUADRON_FACTION : referenced
  TICK ||--o{ PRESENCE_TICK : resolves
  PRESENCE_OBSERVATION ||--o{ PRESENCE_TICK : source
  TICK ||--o{ ACTIVITY : buckets
  TICK ||--o{ ATTRIBUTION : buckets
  CMDR ||--o{ ACTIVITY : performs
  CMDR ||--o{ MISSION : holds
  MISSION ||--o{ MISSION_EFFECT : yields
  CMDR ||--o{ RAW_EVENT : produces
  RAW_EVENT ||--o{ ACTIVITY : derives
  STATION ||--o{ MARKET_STATE : has
  MARKET_STATE ||--o{ MARKET_ITEM : lists
  COMMODITY ||--o{ MARKET_ITEM : typed
  STAR_SYSTEM ||--o{ CONFLICT : hosts
```

---

## Identity and tenancy

**`user`** — `id`, `email` uniq, `display_name`, `password_hash`, `is_global_admin` bool, `is_active` bool, `created_at`, `last_login_at`, `privacy_notice_version` null, `privacy_notice_accepted_at` null (`NFR-PRIV-04`), `session_epoch` int
`session_epoch` is bumped on every password change and when an account is disabled; a session cookie carrying a lower value is rejected, which is how `FR-AUTH-04` ("invalidates all other sessions") holds without a server-side session store (`D-17`)

**`cmdr`** — `id`, `fid` uniq (e.g. `F2899320`), `name`, `name_updated_at`, `first_seen_at`, `last_seen_at`, `quarantined_at` null, `quarantined_by` null, `quarantine_reason` null
Quarantine suspends derivation from this CMDR's submissions without deleting anything (`FR-ING-16`, `FR-ATR-10`)

**`user_cmdr`** — `user_id`, `cmdr_id` uniq, `bound_at`, `bound_by`. Unique on `cmdr_id`: one CMDR, one owner (`FR-AUTH-06`)

**`squadron`** — `id`, `name`, `slug` uniq, `home_faction_id` FK, `contribution_visibility` enum(`aggregate_only`,`officers`,`members`) default `officers`, `settings` JSONB, `created_at`, `deleted_at`

**`squadron_faction`** — `squadron_id`, `faction_id`, `relation` enum(`home`,`ally`,`hostile`,`neutral`). PK `(squadron_id, faction_id)`

**`membership`** — `user_id`, `squadron_id`, `role` enum(`pilot`,`officer`,`admiral`), `status` enum(`active`,`blocked`), `granted_by`, `granted_at`, `blocked_by`, `blocked_at`. PK `(user_id, squadron_id)`

**`invitation`** — `id`, `squadron_id`, `email`, `role`, `token_hash` uniq, `created_by`, `created_at`, `expires_at`, `accepted_at`, `accepted_user_id`

**`api_token`** — `id`, `user_id`, `name`, `token_hash` uniq, `scopes` text[] (`read`,`ingest`), `created_at`, `last_used_at`, `revoked_at`

**`audit_log`** — `id`, `actor_user_id` null, `squadron_id` null, `action`, `target_type`, `target_id`, `before` JSONB, `after` JSONB, `ip` inet, `at`. Append-only; no UPDATE/DELETE grant, additionally enforced by a `BEFORE UPDATE OR DELETE` trigger that raises (`D-18`)
`actor_user_id` is nullable: the `create-admin` CLI has no authenticated actor to attribute the bootstrap to
*Consequence of the trigger, found in Phase 3:* the `ON DELETE SET NULL` on `actor_user_id` and `squadron_id` is **unreachable**. Deleting a referenced `user` or `squadron` makes Postgres issue `UPDATE audit_log SET ... = NULL`, which the trigger rejects, so the delete fails. Nothing in the product hard-deletes either — a squadron is soft-deleted (`UC-12` step 3) and an account is disabled (`UC-13` step 2) — so the spec and the trigger agree and the clauses are simply dead. **Open tension:** `NFR-PRIV-03` promises a user can delete their own CMDR data; if a GDPR erasure ever has to remove a `user` row rather than anonymise it, this trigger blocks it and the erasure path will need to anonymise the audit rows in place — which is itself an UPDATE the trigger rejects. Resolve before Phase 9's retention work.

---

## Galaxy reference (global, shared across squadrons)

**`star_system`** — `system_address` PK bigint, `name`, `x`,`y`,`z` double, `population` bigint, `allegiance`, `government`, `security`, `economy_primary`, `economy_secondary`, `controlling_faction_id` FK, `updated_at`, `updated_source`
Index: `name` (trigram, for search)

**`faction`** — `id` PK, `name` uniq, `allegiance`, `government`, `is_player_faction` bool, `edsm_id` null, `first_seen_at`

**`station`** — `market_id` PK bigint, `system_address` FK, `name`, `station_type`, `is_carrier` bool, `controlling_faction_id` FK null, `distance_ls` double, `pad_large`/`pad_medium`/`pad_small` int, `services` text[], `economies` JSONB, `landing_pads` JSONB, `updated_at`, `updated_source`
Index: `(system_address) WHERE is_carrier = false`

**`monitored_system`** — `squadron_id`, `system_address`, `added_by`, `added_at`, `priority` smallint, `note` text, `removed_at` null. PK `(squadron_id, system_address)`

---

## BGS observations and ticks

**`tick`** — `id`, `detected_at`, `window_start`, `window_end`, `source` enum(`api`,`inferred`,`api_confirmed`), `confidence` numeric, `systems_agreeing` int, `note` text null, `created_at`
Constraint: no overlapping windows — enforced as a GiST exclusion constraint over `tstzrange(window_start, window_end, '[)')`, which needs `btree_gist` (`D-25`). `systems_agreeing` records how many independent systems moved together, because "a single system changing is not enough" and the count is the evidence for the tick

**`presence_observation`** — `id`, `system_address`, `faction_id`, `influence` numeric(8,6), `state`, `active_states` JSONB, `pending_states` JSONB, `recovering_states` JSONB, `happiness`, `observed_at`, `source` enum(`journal`,`eddn`,`edsm`), `source_rank` smallint, `game_version`, `cmdr_id` null, `raw_event_id` null, `tick_id` null
Unique: `(system_address, faction_id, observed_at, source, coalesce(cmdr_id,0))`
Index: BRIN on `observed_at`; btree `(system_address, faction_id, observed_at DESC)`

**`presence_tick`** — resolved value per cell. `tick_id`, `system_address`, `faction_id`, `influence`, `influence_delta`, `state`, `active_states`, `pending_states`, `recovering_states`, `happiness`, `is_controlling` bool, `resolved_from_observation_id`, `is_disputed` bool, `resolver_version`. PK `(tick_id, system_address, faction_id)`
This is the table every UI query reads.

**`conflict`** — `id`, `system_address`, `type` enum(`war`,`civilwar`,`election`), `faction_a_id`, `faction_b_id`, `status` enum(`pending`,`active`,`resolved`), `started_tick_id`, `resolved_tick_id` null, `winner_faction_id` null, `first_seen_at`, `last_seen_at`
**`conflict_day`** — `conflict_id`, `tick_id`, `score_a`, `score_b`, `status`, `observed_at`, `source`. PK `(conflict_id, tick_id)`

*Amended in Phase 6 (`D-30`), from the real data:*

1. **`stake_market_id` is split into `stake_a_market_id` and `stake_b_market_id`.** Each side plays for its own stake — the corpus has 1,361 named stakes across 1,866 conflict sides — and a single column cannot say whose is whose. Both are nullable: 505 sides name none. The journal gives a station *name*; it is resolved to a `MarketID` against `station` and left null when it cannot be placed (domain rule 1).
2. **The faction pair is stored ordered, `faction_a_id < faction_b_id`**, enforced by a check constraint, with the scores swapped to match. The game lists the sides in whatever order it pleases, so without a canonical order the same war seen from two journals is two mirror-image rows. Uniqueness is a *partial* index over `(system, pair, type) WHERE status <> 'resolved'`: one open conflict per pair, and a rematch months later is still a new row.
3. **`conflict_day.status` is added**, because a score line is only interpretable beside the status the conflict had when it was observed — `(0, 0)` while pending and `(0, 0)` while active mean different things.
4. **`status = 'resolved'` is our symbol, never the game's.** The journal writes `pending`, `active` or `""`; the empty string means the conflict is over. Of the 110 empty-status entries in the corpus, 59 carry a 4-0 score.
5. **`conflict_day` is rebuilt from `raw_event`, not written at ingest.** Its key is `(conflict_id, tick_id)` and the tick containing an observation is almost never detected when the journal arrives, so a line written at ingest time would simply be skipped. `edbgs.bgs.conflicts.backfill_conflict_days` rebuilds them once the ticks exist (`D-08`), which is also what moves them when a window is corrected.

---

## Raw ingestion

**`journal_file`** — `id`, `cmdr_id`, `fileheader_timestamp`, `part` int, `filename`, `sha256`, `size_bytes`, `source` enum(`upload`,`plugin`), `game_version`, `game_build`, `uploaded_by`, `uploaded_at`, `status`, `events_read`, `events_stored`, `events_discarded`, `events_unknown`, `error`, `invalidated_at` null, `invalidated_by` null, `invalidation_reason` null
Unique: `(cmdr_id, fileheader_timestamp, part)`
Invalidation is never a delete: the row survives as the record of what was removed and why (`FR-ING-16`)

**`ingest_job`** — `id`, `user_id`, `kind` enum(`journal`,`market`,`plugin_batch`,`edsm_backfill`,`reprocess`), `status` enum(`queued`,`running`,`done`,`failed`), `progress` JSONB, `created_at`, `started_at`, `finished_at`, `error`

**`raw_event`** — `id`, `cmdr_id` null (null for EDDN), `event` text, `timestamp`, `system_address` null, `market_id` null, `payload` JSONB, `journal_file_id` null, `source`, `game_version`, `dedup_hash` bytea uniq, `context_resolved` bool, `is_invalid` bool default false, `parser_version` int, `ingested_at`
Every read path and the reprocess job filter `WHERE is_invalid = false` (`FR-ING-16`)
Index: `(cmdr_id, timestamp)`, `(event, timestamp)`, BRIN on `timestamp`
Partition by month on `timestamp` (retention purge becomes a `DROP PARTITION`)
Consequences of partitioning, settled in Phase 2: the primary key is `(id, timestamp)` and the dedup index is `(dedup_hash, timestamp)`, because Postgres requires the partition key in every unique constraint — not a weakening, since `timestamp` is an input to `dedup_hash`, so equal hashes share a timestamp and a partition. There is deliberately **no `DEFAULT` partition**: a row whose month has none must fail at insert rather than accumulate somewhere undroppable, and `edbgs.ingest.partitions` creates the month before writing. `presence_observation.raw_event_id` therefore carries no foreign key — a single column cannot reference a composite key — and provenance runs through `journal_file_id`, which is what invalidation acts on

**`cmdr_location_history`** — `cmdr_id`, `at`, `system_address`, `market_id` null. PK `(cmdr_id, at)`
Four columns by design (`NFR-PRIV-02`). The context lookup is `ORDER BY at DESC LIMIT 1` on `(cmdr_id, at <= ts)`.

---

## Activity, missions, attribution

**`activity`** — `id`, `cmdr_id`, `tick_id` null, `system_address`, `beneficiary_faction_id` null, `harmed_faction_id` null, `activity_type` enum (see mapping), `magnitude` numeric (credits, tonnes, count — unit per type), `unit` text, `occurred_at`, `raw_event_id`, `mission_id` null, `parser_version`
Index: `(tick_id, system_address, beneficiary_faction_id)`, `(cmdr_id, occurred_at)`

**`mission`** — `id`, `cmdr_id`, `mission_id` bigint (game), `name`, `localised_name`, `giver_faction_id`, `target_faction_id` null, `origin_system_address` null, `destination_system_address` null, `origin_unknown` bool, `state` enum(`accepted`,`completed`,`failed`,`abandoned`,`expired`), `accepted_at` null, `expires_at` null, `resolved_at` null, `influence_reward` text null, `reputation_reward` text null, `raw_accept_event_id` null, `raw_resolve_event_id` null
Unique: `(cmdr_id, mission_id)`

**`mission_effect`** — `id`, `mission_row_id` FK, `system_address`, `faction_id`, `effect` text null (from `FactionEffects[].Effects[].Effect`), `influence_delta` int, `trend` text (the raw `Influence[].Trend` symbol), `tick_id` null
*Amended (`D-22`).* The original shape was `trend enum(up, down)` plus `influence_marker text`. Three things the real data forces:
1. **`influence_delta` is a signed integer**: magnitude is the length of the plus-run (`'++'` -> 2, and the corpus reaches `'+++++'`), sign is the `Up`/`Down` half of the trend. `'++' UpGood` is `+2`; `'+' DownBad` is `-1`. `DownGood` is negative — direction and desirability are separate axes, which is why the raw four-value `trend` symbol is kept alongside the number rather than collapsed into it.
2. **The trend is read from `Influence[]`, never from `Effects[]`.** `Effects[].Trend` uses all four values (`UpGood` 3001, `DownBad` 76, `DownGood` 46, `UpBad` 10); `Influence[].Trend` uses only `UpGood` (3182) and `DownBad` (52); they disagree in 60 entries. An entry may carry `Influence[]` with **no `Effects[]`**, so signing from `Effects[]` loses the change silently. `effect` is therefore nullable.
3. **`system_address` comes from each `Influence[]` entry**, not from the mission's `DestinationSystem`, the giver's system, or where the hand-in happened — one entry may name two different systems. Resolve the name from `star_system` for display only (`D-03`).
Worked example, `MISSION_Salvage_Illegal_name` delivered to Ngalinn: `Aitvas Corp.` `'++' UpGood` in `3107509342922` (Mainani) -> `+2`; `HIP 11241 Patrons of Law` `'+' DownBad` in `2557753529034` (Ngalinn) -> `-1`, from an entry with no `Effects[]`. Encoded in `edbgs.ingest.influence` and asserted against the whole corpus in `tests/test_influence.py`.

**`attribution`** — `tick_id`, `system_address`, `faction_id`, `observed_delta` numeric, `explained_score` numeric, `residual` numeric, `activity_count` int, `breakdown` JSONB, `model_version` int, `computed_at`, `is_divergent` bool, `divergence` numeric. PK `(tick_id, system_address, faction_id)`

*Added in Phase 6:* `is_divergent` and `divergence` carry `FR-ATR-10` — the gap between the latest journal and the latest EDDN observation of the same cell in the same tick, flagged past tolerance for officer review. They live here rather than on `presence_tick` because the tick is the unit of review, and a partial index on `is_divergent` serves the review page without paying for a table that grows with every tick.

`observed_delta` and `residual` are in influence units; `explained_score` is **ordinal and unitless** and is never rendered as a percentage (`FR-ATR-08`, domain rule 8). How an ordinal score can be subtracted from an influence value at all is `D-29`: it cannot, so `normalise` is a saturating *share* of the observed movement rather than a conversion into influence. A row is deleted and rewritten on recomputation, never merged into, so a stale row under an older `model_version` cannot survive beside a newer one for the same cell.

---

## Market

**`commodity`** — `id` PK (game `id`, e.g. `128049152`), `symbol` uniq (`$platinum_name;`), `name` (`Platinum`), `category_symbol`, `category`, `is_rare` bool
Lookups key on `id` or `symbol` only. `Name_Localised` / `Category_Localised` from a non-English client are stored as display text or discarded, never matched (`FR-ING-17`)

**`market_state`** — `market_id` PK (one row per station — latest only, `FR-MKT-02`), `captured_at`, `source` enum(`journal`,`eddn`), `cmdr_id` null, `item_count`, `updated_at`

**`market_item`** — `market_id`, `commodity_id`, `buy_price` int, `sell_price` int, `mean_price` int, `stock` int, `demand` int, `stock_bracket` smallint, `demand_bracket` smallint, `is_producer` bool, `is_consumer` bool. PK `(market_id, commodity_id)`
Write is a transactional `DELETE + INSERT` (or `MERGE`) per station; a snapshot older than the stored `captured_at` is rejected.
Index: `(commodity_id, demand DESC) WHERE demand > 0`, `(commodity_id, stock DESC) WHERE stock > 0`

Adding price history later = a new insert-only `market_item_history` table; read paths above stay unchanged.

*Added in Phase 7:* `market_state.source` is its own two-member enum (`market_source`) rather than a reuse of `observation_source`. EDSM publishes no market data, so a third member would be a state the code must handle and the galaxy can never produce.

*Note on EDDN (`D-31`):* `commodity/3` carries no numeric commodity id, no `SystemAddress` and no `StationType`. `commodity.id` is the game id, so an EDDN line is storable only for a commodity some `Market.json` has already introduced; the journal's `$platinum_name;` and EDDN's `platinum` are joined by `edbgs.market.parser.normalise_symbol`, which strips the game's decoration and is therefore a symbol-to-symbol mapping rather than a name lookup. The monitoring filter is applied to the station resolved from `marketId`, and a market for an unknown station is refused rather than stored with a guessed `is_carrier`.

*Note on placement:* `Market.json` names `StarSystem` and carries no `SystemAddress`, so `station.system_address` is resolved from the name against `star_system` and left null when the name is absent or ambiguous — the same latitude 04-DATA-MODEL.md already takes for conflict stakes, and for the same reason: a name lookup with a null fallback is allowed where the game supplies nothing better, while *keying* on the name is not (domain rule 1). A market that cannot be placed still renders on its own station page and is absent from system-scoped search.

---

## Event → table mapping

**Whitelist.** Anything not listed is dropped at Stage 4 and never stored.

### Position and system state

| Event | Writes | Notes |
|---|---|---|
| `Location` | `star_system`, `station`, `presence_observation`, `cmdr_location_history`, `conflict`, `conflict_day` | `Factions[]` carries influence/state/happiness; `StationFaction` when docked; `Conflicts[]` carries wars, stakes and won days (Phase 6, `D-30`) |
| `FSDJump` | same as `Location` | Primary presence source in normal flight, and where most `Conflicts[]` arrays arrive — 709 of the corpus's 933 conflict entries |
| `CarrierJump` | same as `Location` | Carrier arrival; also updates carrier station row |
| `Docked` | `station`, `presence_observation` (station faction + state), `cmdr_location_history` | Gives pads, services, economies, `StationFaction.FactionState` |
| `Undocked` | `cmdr_location_history` | |
| `SupercruiseExit`, `ApproachBody` | `cmdr_location_history` | Context only |

### Missions

| Event | Writes | Notes |
|---|---|---|
| `MissionAccepted` | `mission` (`accepted`) | `MissionID`, `Faction`, `DestinationSystem`, `Expiry`, `Influence`, `Reputation` |
| `MissionCompleted` | `mission` → `completed`, `mission_effect`, `activity` | `FactionEffects[]` is the primary signal (`FR-ATR-04`); may include several factions and systems |
| `MissionFailed` | `mission` → `failed`, `activity` (negative) | |
| `MissionAbandoned` | `mission` → `abandoned`, `activity` (negative) | |
| `Missions` | reconciliation only | Startup snapshot of `Active`/`Failed`/`Complete`; used to expire stale records, not to create effects |

### Combat and crime

| Event | Writes | `activity_type` |
|---|---|---|
| `Bounty` | `activity` | `bounty_issued` — beneficiary from `Rewards[].Faction`, harmed from `VictimFaction` |
| `FactionKillBond` | `activity` | `combat_bond_issued` — war/civil war score |
| `CapShipBond` | `activity` | `capship_bond` |
| `RedeemVoucher` | `activity` | `bounty_redeemed` / `bond_redeemed` — influence lands with the **redeeming station's** faction, resolved from the timeline's `MarketID` and `station.controlling_faction_id`, **not** from the event's `Factions[]`, which lists the issuing factions (`D-21`). `Type` is mixed-case (`bounty`, `CombatBond`, `trade`, `settlement`, `codex`) — match case-insensitively |
| `PayBounties`, `PayFines` | `activity` | `fine_paid` — beneficiary is the fined faction |
| `CommitCrime` | `activity` | `crime_committed` — negative for system controlling faction |
| `Died` | `activity` | `died` — context only, no influence |

### Trade and exploration

| Event | Writes | `activity_type` |
|---|---|---|
| `MarketSell` | `activity` | `trade_sell` — magnitude = profit (`TotalSale - Count*AvgPricePaid`) |
| `MarketBuy` | `activity` | `trade_buy` — magnitude = spend |
| `MultiSellExplorationData`, `SellExplorationData` | `activity` | `cartographics` — magnitude = credits, beneficiary = station faction |
| `SellOrganicData` | `activity` | `exobiology` |
| `SellMicroResources` | `activity` | `bartender_sale` |
| `SearchAndRescue` | `activity` | `search_rescue` |
| `Market` (journal stub) | nothing | Signals that `Market.json` was written; no prices inside |
| `Market.json` file | `market_state`, `market_item`, `station`, `commodity` | Full commodity table |

### Identity

| Event | Writes | Notes |
|---|---|---|
| `Fileheader` | `journal_file` | `part`, game version |
| `Commander` | `cmdr` | `FID` + `Name` |
| `LoadGame` | `cmdr` | **Credits, ship, loan stripped before row construction** (`NFR-PRIV-01`) |
| `SquadronStartup` | `cmdr` metadata | In-game squadron name, informational only — does not grant site membership |

### Explicitly dropped

`ReceiveText`, `SendText`, `Friends`, `Music`, `Materials`, `MaterialCollected`, `ShipLocker`, `Loadout`, `StoredShips`, `Shipyard*`, `Cargo`, `CargoTransfer`, `Statistics`, `Rank`, `Progress`, `Reputation`, `EngineerProgress`, `Powerplay`, `NpcCrewPaidWage`, `ReservoirReplenished`, `ShipTargeted`, `FSSSignalDiscovered`, `SAASignalsFound`, `Scan`, `RefuelAll`, `RepairAll`, `UnderAttack`, `ColonisationConstructionDepot`, `ColonisationContribution` *(deferred, D-11)*.

---

## Notes from the sample data

*Every figure below is produced by `python scripts/journal_corpus.py`; re-run it after adding fixtures rather than trusting these numbers.*

- *Superseded twice (answer to `OQ-01`).* The original note said the two supplied journals contain zero BGS action events. The corpus is now **713 files, 383,335 lines, 183 MB, 201 distinct event names, 0 unparseable lines**, and it exercises nearly the whole whitelist. Verified counts:

| Group | Counts |
|---|---|
| Missions | 2,707 `MissionAccepted`, 2,464 `MissionCompleted`, 193 `MissionFailed`, 37 `MissionAbandoned`, 871 `Missions` snapshots |
| Combat and crime | 1,511 `Bounty`, 533 `CommitCrime`, 432 `FactionKillBond`, 150 `RedeemVoucher`, 47 `PayBounties`, 19 `PayFines`, 8 `Died` |
| Trade | 2,242 `MarketBuy`, 969 `MarketSell` |
| Exploration and other sales | 41 `MultiSellExplorationData`, 7 `SearchAndRescue`, 6 `SellOrganicData`, 4 `SellExplorationData` |
| Position and presence | 4,988 `SupercruiseExit`, 4,245 `FSDJump`, 4,045 `Undocked`, 4,037 `Docked`, 2,203 `Market` stubs, 1,071 `ApproachBody`, 871 `Location`, 29 `CarrierJump` |

- **Two whitelist events remain unfixtured**: `CapShipBond` and `SellMicroResources`. Both are rare in ordinary play; their mapping rows stay written from documentation until a journal containing them turns up.
- **Every file is Live.** 16 distinct `gameversion` builds from `4.0.0.1904` to `4.3.1.0`, and no `3.8.x` anywhere — so `FR-ING-15`'s *rejection* path still has no fixture and must be tested against a synthesised header until a real Legacy journal exists.
- **Every file is `English/UK`.** `FR-ING-17` asks for a fixture *pair* — the same activity from an English and a non-English client — and that pair still does not exist. The `*_Localised` fields are present throughout, so the "never key on the localised string" rule is testable; what is not yet testable is that two languages produce identical rows.
- **Two commanders**: `F2899320` (497 files) and `F10394893` (184 files); 32 files carry no FID at all. **No single file mixes FIDs**, which is what makes the per-file `(cmdr_id, fileheader_timestamp, part)` key in `journal_file` safe. The two-CMDR split also gives `FR-AUTH-06` (one CMDR, one owner) and per-CMDR attribution real data rather than a copy of one pilot.
- **Degenerate files are already present**, and are first-class Phase 2 cases rather than accidents: one 0-byte file (`Journal.2025-04-06T231630.01.log`) and two containing only a `Fileheader` line. `UC-01` 5b says a file with no monitored activity succeeds with 0 stored — that is a normal outcome, not an error. Every non-empty file starts with `Fileheader`, so the "first line must be `Fileheader`" rule has no counter-example here and its failure path also needs synthesising.
- **`FactionEffects[].Trend` contradicts this document, confirmed at scale.** `mission_effect.trend` is specified as `enum(up, down)`. All four real values occur: `UpGood` (6,345), `DownBad` (128), `DownGood` (46), `UpBad` (10). Direction and desirability are *two* axes — `DownGood` is a fall in influence that is good for the beneficiary — and collapsing them to one loses the distinction attribution depends on. The column must carry both, or map them with the discard made explicit. **Resolve before Phase 5.**
- **`influence_marker` runs longer than documented.** This document gives `+`, `++`, `+++`; the real distribution is `++` (2,319), `+++` (472), `+` (246), `+++++` (217), `++++` (66). The column is `text` so nothing breaks, but any code treating `+++` as the maximum is wrong. Note that no *negative* marker appears anywhere in the corpus: direction lives in `Trend`, not in the marker.
- **`RedeemVoucher` names its factions directly, and they are not the beneficiary** (`D-21`, resolved). The event carries `Factions[]` (`{Faction, Amount}`) — the factions that *issued* the vouchers — plus a `Type`. The BGS effect lands with the faction controlling the station where they were cashed in, which the event does not state: resolve it from `cmdr_location_history` at that timestamp for the `MarketID`, then `station.controlling_faction_id`. `Factions[]` stays in the raw payload as issuing detail. Observed `Type` values are **mixed-case and inconsistent**: `bounty` (100), `CombatBond` (31), `trade` (9), `settlement` (6), `codex` (4). Match case-insensitively or on an explicit map; never on a bare equality with one spelling.
- **`Market.json` is checked in** at `tests/fixtures/markets/Market.json`: `MarketID 4319465731`, `Zeppelin Beacon` (Coriolis) in `Col 285 Sector OX-U d2-45`, **354 items** — exactly the file the note below describes. 2,203 `Market` journal stubs are also present, but those carry no prices, which is why the file itself was needed for Phase 7.
- `Location` on a fleet carrier reports `StationFaction: {"Name": "FleetCarrier"}` — a synthetic name that must never be inserted into `faction`.
- The sample `Market.json` (`MarketID 4319465731`, 354 items) is a Coriolis; the carrier market in the same session has the identical shape, which is exactly why `is_carrier` is decided from `StationType`, not from the data shape.
- `Population` differed between the two sessions for the same system (170,019,400 → 174,287,397), confirming `star_system` fields need `updated_at`/`updated_source` rather than being treated as static.
