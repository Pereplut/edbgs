# 07 — Open questions and assumptions

`OQ-*` needs an answer. `AS-*` is an assumption taken to keep moving; overrule any of them and the affected docs change.

An answered `OQ-*` keeps its row and its ID — the question is marked **Answered** and the answer itself goes in §Answers, so the reasoning that depended on it stays readable.

---

## Open

| ID | Question | Blocks | Why it matters |
|---|---|---|---|
| OQ-01 | A journal containing real BGS activity — missions accepted and handed in, bounties, vouchers redeemed, exploration data sold | Phase 5 | **Answered.** `tests/fixtures/journals/` now holds 713 files / 383,335 lines across two commanders, covering every whitelisted event except `CapShipBond` and `SellMicroResources` — including 1,511 `Bounty`, 432 `FactionKillBond`, 150 `RedeemVoucher`, 533 `CommitCrime` and 2,464 `MissionCompleted`. Counts and the divergences the real data exposed are in `04-DATA-MODEL.md` "Notes from the sample data". **Residual:** no Legacy journal (`FR-ING-15` rejection) and no non-English journal (`FR-ING-17` pair); both are synthesised in `tests/fixtures/synthetic/`, and a synthesised fixture proves the code, not the game. `Market.json` **has since been supplied** (`tests/fixtures/markets/`). Two whitelisted events, `CapShipBond` and `SellMicroResources`, remain unfixtured |
| OQ-02 | Which community tick API, and is it reachable from the deployment host? | Phase 5 | **Answered** (see §Answers): EDCD's BGS tick detector at <https://tick.edcd.io/>. Implemented in `edbgs.sources.tick_api` against the contract **verified against the live service** rather than assumed — `/api/tick` returns a bare JSON string, which a client written from a guess would have read as "no tick" forever, and that is exactly the quiet failure `D-26` refused to risk. `fetch_api_tick` and `sync_api_ticks` now confirm inferred windows and record ticks our own data could not show; `D-35` supersedes `D-26`. Reachability is deployment configuration (`EDBGS_TICK_API_ENABLED`), and the inferred detector remains the signal that works without it |
| OQ-03 | Should a *removed* monitored system stop appearing in views, or stay visible as historical? | Phase 3 | **Answered** (see §Answers): hidden from the lists, still reachable by direct link. This confirms the assumption Phase 3 was built on rather than overturning it — `removed_at` is a tombstone, the monitored-systems query filters on it and the system page deliberately does not (`api/html/systems.py`). No code change followed |
| OQ-04 | Invitation delivery — copy-paste link, or SMTP? | Phase 1 | **Answered** (see §Answers): an officer generates a link, valid 24 hours or until it is used, and the invitee creates their own account and password. That confirms `AS-05` rather than merely assuming it — no mail server in v1. Implemented in Phase 1; `FR-AUTH-02`'s default was amended from 7 days to 24 hours to match |
| OQ-05 | Retention default for raw events: 180 days proposed. Acceptable given the "forever" answer applied to tick history? | Phase 9 | **Answered** (see §Answers): 180 days. Derived data is forever either way; this only bounds how far back a *reparse* can reach. Two consequences for Phase 9: the purge is a partition **drop** rather than a delete (`raw_event` is already range-partitioned by month for exactly this, `ingest/partitions.py`), which means the real boundary is the oldest *retained partition*, not the day 180 days ago; and `NFR-PRIV-04` requires the figure to appear in the privacy notice, so the notice text and its acknowledged version move with this number |
| OQ-06 | When a pilot leaves a squadron, do their historical activity rows stay attributed to that squadron's views? | Phase 6 | **Answered** (see §Answers): yes, they stay. This confirms `AS-06` rather than overturning it, so Phase 6 shipped on the right assumption and no code change follows. Note it does **not** conflict with `NFR-PRIV-03`: an *erasure request* anonymises the rows and keeps the tick aggregates, which is a different operation from leaving a squadron and remains the pilot's own right |
| OQ-07 | Does the home faction ever change for a squadron, and must history be re-framed if it does? | Phase 3 | **Answered** (see §Answers): the home faction may change, and history is left untouched — the setting applies going forward only. Confirms what Phase 1 already does: `update_squadron_settings` rewrites `home_faction_id` and audits the before/after, and nothing rewrites past observations, ticks or attribution |
| OQ-08 | Should the site expose anything at all to unauthenticated visitors (a landing page)? | Phase 1 | **Answered** (see §Answers): the landing page carries the project name **Sich** and a login form, and nothing else. `/login` and `/invite/{token}` remain the entire unauthenticated surface, asserted by test. `00-OVERVIEW.md` now records `Sich` as the project name against the `edbgs` codename |
| OQ-09 | Are contribution leaderboards (`FR-ATR-09`) ever going to be competitive — ranking pilots against each other rather than showing squadron totals? | Phase 6 | **Answered** (see §Answers): no leaderboard is required at all, so the question of whether ranking is competitive does not arise. `FR-ATR-09` is **withdrawn from v1** (`D-28`); per-CMDR contributions remain visible in the attribution breakdown under `contribution_visibility` (`FR-TEN-05/06`), which is a different feature and is unaffected. The trust concern is answered by `FR-ATR-10` alone, which Phase 6 implements |
| OQ-10 | Which alert channel for `NFR-OPS-06` — ntfy, Discord webhook, or email — and who receives it? | Phase 4 | **Answered** (see §Answers): a Discord webhook. `scripts/healthcheck.py` already POSTs a Discord-shaped body when `--notify` names a `discord.com/api/webhooks` URL, so nothing in the check changes — what remains is deployment configuration (the webhook URL, and who watches that channel), not code. This contradicts nothing: Discord *notifications* about BGS state are deferred, but an ops alert is not a game feature |

Also unresolved from the deferred set: the privacy notice text itself (`NFR-PRIV-04`) needs writing by whoever is comfortable being the data controller for the deployment — that is a person, not a component.

---

## Assumptions taken

| ID | Assumption | Source |
|---|---|---|
| AS-01 | Home faction is **per squadron**, not global. Ukrainian Pilots Federation is the first squadron's home faction, not a constant in the code | Answer 1 says one home faction; answer 15 says multi-tenant. Only per-squadron satisfies both |
| AS-02 | The 4 MB cap is **per file**; a request may carry up to 50 MB across files | Answer 5 gives multi-select and 4 MB without saying which. Long sessions produce files above 4 MB, so the cap must be configurable and its rejection explicit |
| AS-03 | "Discard unmonitored" is applied **after** location context is resolved, and position events are exempted as thin timeline rows | Answer 5 taken literally would break `Bounty`, `RedeemVoucher` and `MissionCompleted`, none of which carry a system field |
| AS-04 | Unresolved missions are retained until `expires_at + 10 days`, falling back to `accepted_at + 10 days` | Answer 9 says ten days. Some missions have 28-day expiry, so a flat 10 days would discard live missions |
| AS-05 | Invitations are copy-paste links; no mail server in v1 | Originally not specified; **confirmed** by the answer to `OQ-04` |
| AS-06 | Officer "block" suspends a **membership**, not an account; only Admin disables an account globally | Answer 14 gives officers block rights, but multi-tenancy means a global block would let an officer of A lock out a pilot of B |
| AS-07 | Officers may edit squadron settings (home faction, visibility) but not delete uploads or edit ingested records. Removing bad data is an **admin** action and works by invalidating the source, never by editing rows (`FR-ING-16`) | Answer 14 asked what officers do "beyond add/remove systems". Editing observed data would break provenance. *Amended:* the original wording said corrections happen by reprocessing, which is wrong — reprocessing rebuilds from the same raw events and cannot remove a bad submission |
| AS-08 | `contribution_visibility` is a per-squadron setting with three values, not per-user | Answer 8 asked for "an option in server roles to specify who can see" |
| AS-09 | Market history is not kept; the schema allows adding it without changing read paths | Answer 11 |
| AS-10 | Adding a system backfills from EDSM only. Own past journals are **not** replayed, because unmonitored events were discarded at ingest | Direct consequence of answer 5 |
| AS-11 | In-game squadron membership (`SquadronStartup`) does not grant site membership | Security: journal content is user-supplied and must never confer authorisation |
| AS-12 | Attribution weights are ordinal config values, hand-set, versioned | Answer 4 chose the residual model; fitted weights would need labelled data that does not exist yet |
| AS-13 | Live galaxy only; Legacy submissions are rejected rather than stored in a parallel namespace | Nobody asked for Legacy tracking, and supporting both would double every observation table |
| AS-14 | Invalidation deletes derived rows but keeps raw events marked invalid | Keeps the audit trail of what was removed; a hard delete would make the removal itself unauditable |
| AS-15 | The alerting check runs outside the compose stack | A monitor inside the stack cannot report that the stack is down |
| AS-16 | The deployment has a single data controller (the operator), not one per squadron | Multi-tenant hosting for unrelated groups would change the GDPR analysis; assumed all squadrons are under one operator's responsibility |

---

## Answers

Where each of these landed:

- **OQ-01** — verified against the fixtures (twice: once at 19 files, again after the corpus grew to 713) and written up in `04-DATA-MODEL.md` "Notes from the sample data", which previously claimed the opposite, and in `06-PLAN.md`. Three divergences surfaced from the real data; **all three are now decided**: `mission_effect` stores a signed integer read from `Influence[].Trend` (`D-22`, which also settles the `+++++` markers), and `RedeemVoucher` attributes to the redeeming station's faction (`D-21`).
- **OQ-04** — implemented. `FR-AUTH-02` amended to a 24-hour default; `EDBGS_INVITATION_TTL_HOURS` replaces the days setting; single-use on acceptance was already in place.
- **OQ-08** — implemented. `edbgs.PROJECT_NAME` is `Sich`, injected into every template; the login page is the landing page and carries the name and the form.
- **OQ-03** and **OQ-07** — both answers confirm the assumptions Phase 3 was already built on, so propagating them changed the documents and not the code. A removed system stays reachable by direct link; a home-faction change is forward-only.
- **OQ-09** — no leaderboard. `FR-ATR-09` is withdrawn from v1 rather than deleted (`D-28`): the ID keeps its row, marked withdrawn, because `06-PLAN.md` and this file both reason about it. Phase 6 therefore ships the attribution panel and the residual without any pilot-ranking surface, which also removes the trust problem the question was asking about — there is nothing to inflate a number *for*. `contribution_visibility` is untouched; it governs `FR-TEN-05/06`, not the withdrawn requirement.
- **OQ-02** — EDCD's tick detector. The contract was read off the running service before anything was written against it, because `D-26`'s argument for leaving the seam empty was specifically that a *plausible* endpoint is more dangerous than no endpoint: `GET /api/tick` answers with a bare JSON string (`"2026-10-30T16:58:04+00:00"`), and `GET /api/ticks?start=&end=` with `[{"TIME": "..."}]`. Two consequences worth keeping: a client expecting an object would have reported "no tick" indefinitely, and a calendar day can carry two ticks (2026-10-26 did), so nothing treats a tick as daily. Ticks are now `api_confirmed` where the API agrees with a window we inferred, and the API can contribute a tick of its own for a period we had no observations either side of. A poll every ten minutes plus a daily reconciliation over the detector's own lookback — the latter because journals arrive late, so a tick can become inferrable long after the API's "latest" has moved past it.
- **OQ-05** — 180 days, as proposed. The number is a *floor on reparse reach*, not a privacy ceiling: derived rows are forever, so purging raw events costs the ability to rebuild them from source, which is why `FR-ING-14`'s boundary has to be recorded and surfaced rather than silently passed. Because `raw_event` is partitioned by month, the purge drops whole partitions and the honest boundary is the start of the oldest retained one — up to a month older than "today minus 180 days", and it must be reported as what it is rather than rounded to the nominal figure. `NFR-PRIV-04` also ties the figure to the privacy notice, so changing it later is a notice change and a re-acknowledgement, not just a setting.
- **OQ-06** — yes, rows stay attributed. Confirms `AS-06`; Phase 6 was built this way and nothing changes. The alternative would erase tick history retroactively, which would make every past attribution panel disagree with itself depending on who had since left. Distinct from `NFR-PRIV-03` erasure, which anonymises the pilot and preserves the aggregate.
- **OQ-10** — Discord. `NFR-OPS-06` is narrowed from "ntfy or Discord webhook" to a Discord webhook; `scripts/healthcheck.py` needed no change, since it already detects a Discord URL and sends the payload shape Discord expects. Who receives the alert is a deployment question and is recorded in `.env.example`, not in the schema.

| Question_ID | Answer_text                                                                                                                                                                                              |
|-------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| OQ-01       | Files in `tests/fixtures/journals` should be checked. Influence changes such as `+++` should be converted into positive and negative integers respectively                                               |
| OQ-04       | An oficer generates a link that is active for 24 hours or if the link was used(i.e. a new account has been created). The person who uses the link will be able to create own account and set a password. |
| OQ-08       | Landing page should contain a name of the project - `Sich` and a form with login and password                                                                                                            |
| OQ-03       | Star system removed from monitoring should become hidden, but reachable by direct link                                                                                                                   |
| OQ-07       | It is possible to change the home faction. The history is untouched                                                                                                                                      |
| OQ-10       | Discord                                                                                                                                                                                                  |
| OQ-09       | No leaderboard is required                                                                                                                                                                               |
| OQ-02       | Use API from  https://tick.edcd.io/ |  
| OQ-05       | 180 days                                                                                                                                                                                                 |
| OQ-06       | Yes, historical activity rows stay attributed to that squadron                                                                                                                                           |


## Deliberately excluded

| Item | Reason |
|---|---|
| Inara scraping | Prohibited by their terms; the read data does not exist in their API (D-01) |
| Colonisation tracking | Answer 13 |
| Discord notifications | Answer 18 |
| Route planning, price history | Answers 10 and 11 |
| Public registration, public data | Requirement: restricted access |
| Forwarding any data to EDDN/Inara/third parties | Answer 10: players run facilities they do not want shared |
