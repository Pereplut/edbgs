# 02 — Use cases

Format: actor, precondition, main flow, alternates, covered requirements.

---

## UC-01 — Pilot uploads journals after a session

**Actor:** Pilot · **Pre:** logged in, at least one CMDR bound

1. Pilot selects several `Journal.*.log` files on the upload page.
2. Server validates each: size ≤ 4 MB, parses first line as `Fileheader`, extracts `FID` from `Commander`/`LoadGame`.
3. Server checks the FID is bound to the uploading user.
4. Each accepted file is enqueued; the page shows a per-file row with live status.
5. Worker parses, deduplicates, resolves location context, filters to monitored systems, writes raw + activity + presence rows.
6. Page shows per file: events read, events stored, events discarded (unmonitored), unknown events, errors.

**Alternates**
- 4a. File exceeds size cap → that file is rejected with a reason; the rest proceed. `FR-ING-02`
- 3a. FID unknown → server offers to bind it to the current user; refuses if it belongs to another user, and audits the attempt. `FR-AUTH-06`
- 5a. File already ingested (same `(fid, fileheader_timestamp, part)`) → reported as "already processed, N new events" after per-event dedup. `FR-ING-08`
- 5b. File contains no monitored-system activity → succeeds with 0 stored, which is a normal outcome, not an error.

**Covers:** `FR-ING-01/02/04/08/10`, `FR-AUTH-05/06`

---

## UC-02 — Pilot's journals arrive automatically via the EDMC plugin

**Actor:** Pilot (via plugin) · **Pre:** API token with `ingest` scope configured in EDMC

1. Plugin tails the active journal, batching new lines (default: 30 s or 200 lines).
2. Plugin POSTs `{cmdr, fid, lines[]}` to `/api/v1/ingest/journal-lines`.
3. Server enqueues the batch through the same pipeline as UC-01.
4. Plugin retains unacknowledged batches locally and retries with backoff; the server's idempotency makes retries safe.

**Alternates**
- 2a. Server unreachable → plugin queues to a local SQLite spool and replays on reconnect.
- 3a. Token revoked → `401`; plugin surfaces a message in EDMC and stops retrying.

**Covers:** `FR-ING-05/08/09`, `FR-API-02/03`

---

## UC-03 — Pilot uploads `Market.json` for a private facility

**Actor:** Pilot · **Pre:** docked at a station in a monitored system

1. Pilot uploads `Market.json` through the same form.
2. Server routes by `event == "Market"` and `Items[]` presence.
3. If `StationType == "FleetCarrier"`, the station is flagged `is_carrier`.
4. The station's current market state is replaced; `captured_at` and source recorded.
5. Station page shows the commodity table with a freshness indicator.

**Alternates**
- 2a. `MarketID` unknown → station stub created from the file, enriched later from a `Docked` event.
- 4a. An existing snapshot is newer than the uploaded one → upload is ignored, and the pilot is told so.

**Covers:** `FR-MKT-01/02/03`, `FR-ING-03`

---

## UC-04 — Officer adds a system to monitoring

**Actor:** Officer · **Pre:** officer of the target squadron

1. Officer types a system name or `SystemAddress`.
2. Server resolves against EDSM and shows the candidate with controlling faction and population.
3. Officer confirms, optionally setting priority and a note.
4. System is added to the squadron's list; an EDSM backfill job is queued.
5. Backfill writes historical influence/state observations; the system page becomes useful immediately rather than after the next tick.
6. The action is audited.

**Alternates**
- 2a. Ambiguous name → candidate list with coordinates and population for disambiguation.
- 3a. Already monitored by this squadron → no-op with a message.
- 3b. Already monitored by another squadron → added for this squadron; no duplicate ingestion.

**Covers:** `FR-MON-01/02/04/05`, `FR-TEN-04`, `FR-AUTH-09`

---

## UC-05 — Pilot inspects one system

**Actor:** Pilot

1. Opens a system from the monitored list, search, or a faction page.
2. Page shows system header, then the faction table sorted by influence: name, influence, delta since previous tick, active/pending/recovering states, happiness, home/ally/hostile marker.
3. Influence chart over a selectable range, one line per faction, tick-bucketed.
4. Conflict panel if a war/civil war/election is active: participants, day score, stake.
5. Station list with controlling faction, pad size, distance, market freshness; carriers collapsed by default.
6. Recent squadron activity in this system, grouped by tick, subject to `contribution_visibility`.
7. Outbound Inara link.

**Alternates**
- 2a. No data newer than 2 ticks → the page is marked stale and names the newest source.
- 6a. Visibility is `aggregate_only` → totals per activity type, no CMDR names.

**Covers:** `FR-UI-01/04/05/08`, `FR-BGS-01/02/03`, `FR-TEN-05/06`

---

## UC-06 — Officer reviews all monitored systems

**Actor:** Officer

1. Opens the monitored systems page for a squadron.
2. Table: system, home-faction influence, delta since last tick, rank among factions in-system, active state, conflict flag, data age, priority.
3. Sorts by any column; filters by state, conflict, staleness, priority.
4. Drills into a system (UC-05).

**Covers:** `FR-UI-02/05`, `FR-BGS-01`

---

## UC-07 — Pilot views a minor faction across systems

**Actor:** Pilot

1. Opens a faction from a system page or by search.
2. Page lists every monitored system where the faction is present: influence, rank, state, delta, controlling flag.
3. Sortable; totals shown (systems present, systems controlled).
4. Outbound Inara link to that faction.

**Covers:** `FR-UI-03/08`

---

## UC-08 — Officer explains a tick

**Actor:** Officer · **Pre:** a tick has been detected

1. Opens the tick view or the attribution panel for a system.
2. Per (system, faction): observed influence delta; the list of our pilots' recorded actions in that tick with direction and magnitude; the explained score; the residual.
3. Residual above a threshold is flagged as third-party or NPC activity.
4. Officer drills into the underlying activity rows, subject to visibility settings.

**Alternates**
- 1a. Tick detection is low-confidence → the panel is labelled provisional and shows the detection window.
- 2a. No pilot activity recorded → the whole delta is residual, stated plainly.

**Covers:** `FR-ATR-01/07/08`, `FR-BGS-07`

---

## UC-09 — Mission spanning several uploads

**Actor:** system (parser)

1. Day 1 upload contains `MissionAccepted` (`MissionID=871234567`, giver faction, destination, expiry).
2. Mission is stored as `accepted`.
3. Day 4 upload contains `MissionCompleted` for the same `MissionID`, with `FactionEffects[]`.
4. Parser matches on `(fid, mission_id)`, transitions to `completed`, records effects, attributes them to the tick containing the completion timestamp.
5. If files arrive in reverse order, the completion is recorded first with `origin_unknown = true`, and the later `MissionAccepted` backfills the origin without changing attribution.

**Alternates**
- 3a. `MissionFailed` / `MissionAbandoned` instead → negative effect recorded for the giver faction.
- 3b. Nothing ever arrives → the mission is marked `expired` after `expires_at + 10 days`.

**Covers:** `FR-ATR-02/03/04/05/06`, `FR-ING-09`

---

## UC-10 — Pilot finds where to sell a commodity

**Actor:** Pilot

1. Opens commodity search, enters a commodity, chooses buy or sell.
2. Table across monitored systems: station, system, price, demand or stock, pad size, distance to star, data age, controlling faction.
3. Carriers hidden unless explicitly included.
4. Sorts by price or freshness.

**Covers:** `FR-MKT-04/05/03`

---

## UC-11 — Officer invites a pilot

**Actor:** Officer

1. Creates an invitation for role `pilot` in their squadron, entering an email.
2. Server issues a single-use token with expiry; the officer copies the link (no mail server in v1).
3. Invitee sets a password, accepts, and lands as a `pilot` of that squadron.
4. Audited at creation and acceptance.

**Alternates**
- 1a. Officer attempts to invite at role `officer` → refused; only admiral or admin may. `FR-AUTH-02`
- 3a. Token expired or already used → refused with a clear message.

**Covers:** `FR-AUTH-01/02/09`

---

## UC-12 — Admiral restructures a squadron

**Actor:** Admiral

1. Promotes a pilot to officer, or demotes an officer.
2. Creates a new squadron, sets its home faction, seeds its monitored systems.
3. Deletes a squadron: soft-deleted, membership revoked, galaxy data untouched.
4. All steps audited.

**Covers:** `FR-AUTH-07/09`, `FR-TEN-01/03`

---

## UC-13 — Admin operates the system

**Actor:** Admin

1. Reviews the audit log across squadrons.
2. Disables a user account globally after abuse.
3. Purges raw events older than N days.
4. Triggers reprocessing after a parser change; derived rows are rebuilt from retained raw events.
5. Reviews `/healthz`: EDDN connection age, last EDSM poll, queue depth, parse failure rate.

**Covers:** `FR-ING-12/14`, `FR-AUTH-09`, `NFR-OPS-03`

---

## UC-14 — EDDN keeps an unvisited system current

**Actor:** system (EDDN subscriber)

1. Subscriber receives a `journal/1` message for a monitored `SystemAddress` from an unrelated commander.
2. Message is validated, `softwareName`/`gameversion` recorded, uploader id ignored beyond deduplication.
3. Faction presences are written as observations with `source = eddn`.
4. If a journal observation from one of our own pilots exists for the same tick, ours wins by precedence; the EDDN row is retained for provenance.

**Covers:** `FR-ING-06`, `FR-BGS-08/09`
