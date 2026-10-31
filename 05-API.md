# 05 — HTTP surface

Two surfaces from one app: HTML routes (session cookie, HTMX partials) and `/api/v1` (bearer token, JSON). Both go through the same permission layer.

## Auth

- **Browser:** signed session cookie, `HttpOnly`, `SameSite=Lax`, `Secure`. CSRF token on every state-changing form.
- **Machine:** `Authorization: Bearer <token>`. Token carries scopes `read` and/or `ingest`, and inherits the owner's memberships and roles (`FR-API-03`).
- **Squadron context:** requests that read scoped data take `?squadron=<slug>`; without it, the user's default squadron is used. A user with no membership in the requested squadron gets `404`, never `403` (do not leak existence).

## Error model

```json
{"error": {"code": "file_too_large", "message": "Journal exceeds 4 MB limit", "details": {"filename": "Journal.2026-03-30.log", "size": 5242880, "limit": 4194304}}}
```

Codes: `unauthenticated`, `forbidden`, `not_found`, `validation_failed`, `file_too_large`, `unsupported_file`, `cmdr_not_bound`, `cmdr_claimed`, `conflict`, `rate_limited`, `maintenance`, `internal`.

`maintenance` is a `503` and carries `Retry-After`. It is the only code a client should treat as "come back and send this again" rather than as a verdict on the request: read-only maintenance (`NFR-OPS-07`, `D-37`) refuses every write while a migration runs, and the batch that was refused is still good. Added in Phase 9 — the list above previously had no code for "temporarily closed", and reusing `internal` would have told the plugin a batch had failed when nothing was wrong with it.

---

## HTML routes

| Route | Role | Purpose |
|---|---|---|
| `GET /login`, `POST /login`, `POST /logout` | — | Session |
| `GET /invite/{token}`, `POST /invite/{token}` | — | Accept invitation, set password |
| `GET /` | pilot | Dashboard: squadron summary, systems needing attention, recent ticks |
| `GET /systems` | pilot | Monitored systems table, sortable/filterable (`UC-06`) |
| `GET /systems/{system_address}` | pilot | System detail (`UC-05`) |
| `GET /systems/{system_address}/activity` | pilot | Activity by tick, visibility-filtered |
| `GET /factions/{faction_id}` | pilot | Faction across monitored systems (`UC-07`) |
| `GET /stations/{market_id}` | pilot | Station detail + market table |
| `GET /market` | pilot | Commodity search (`UC-10`) |
| `GET /ticks`, `GET /ticks/{id}` | pilot | Tick list and tick diff |
| `GET /upload`, `POST /upload` | pilot | Multi-file journal / `Market.json` upload |
| `GET /jobs/{id}` | pilot | HTMX-polled job status partial |
| `GET /me` | pilot | Profile, CMDR bindings, password, API tokens |
| `GET /squadrons/{slug}/members` | officer | Members, roles, block/unblock |
| `GET /squadrons/{slug}/systems`, `POST`, `DELETE` | officer | Monitoring list (`UC-04`) |
| `GET /squadrons/{slug}/invitations`, `POST` | officer | Invitations |
| `GET /squadrons/{slug}/settings` | officer | Home faction, relations, `contribution_visibility` |
| `GET /squadrons/{slug}/review` | officer | Cells where journal and EDDN disagree beyond tolerance (`FR-ATR-10`) |
| `GET /squadrons`, `POST`, `DELETE /squadrons/{slug}` | admiral | Squadron lifecycle |
| `GET /admin/users`, `GET /admin/audit`, `GET /admin/ops` | admin | Global administration (`UC-13`) |

---

## JSON API `/api/v1`

### Ingest (scope `ingest`)

| Method | Path | Body | Notes |
|---|---|---|---|
| `POST` | `/ingest/journal` | multipart, repeated `files` | ≤ 4 MB/file, ≤ 50 MB/request → `202 {job_id}` |
| `POST` | `/ingest/journal-lines` | `{cmdr, fid, lines: [str]}` | EDMC plugin; ≤ 1000 lines → `202 {job_id, accepted, duplicates}`. `duplicates` is whole-batch, by content hash (`D-32`): a replay of the identical batch is reported and not re-queued; a partial overlap is queued and deduplicated per event instead. `fid` is the identity and is verified against any `Commander` line in the batch; `cmdr` is display only |
| `POST` | `/ingest/market` | `Market.json` body or multipart | → `202 {job_id}` |
| `GET` | `/ingest/jobs/{id}` | — | `{status, progress, per_file: [...], errors: [...]}` — scope `ingest`, not `read`: the caller that needs it is the one that submitted the work, and the plugin holds an `ingest` token only. A job is the caller's own submission rather than squadron-scoped data, so another user's job is `404` |

### Read (scope `read`)

| Method | Path | Notes |
|---|---|---|
| `GET` | `/systems` | Monitored systems; `?squadron`, `?sort`, `?state`, `?conflict`, `?stale_ticks`, `?page` |
| `GET` | `/systems/{system_address}` | Header, current presences, stations, conflicts |
| `GET` | `/systems/{system_address}/influence` | `?from`, `?to`, `?faction` → tick-bucketed series for charting |
| `GET` | `/systems/{system_address}/activity` | `?tick`, `?faction`; visibility-filtered |
| `GET` | `/factions/{faction_id}` | Presence across monitored systems |
| `GET` | `/factions?search=` | Name search within monitored data |
| `GET` | `/stations/{market_id}` | Station + market, `?include_carriers` |
| `GET` | `/market/search` | `?commodity`, `?mode=buy\|sell`, `?min_pad`, `?max_age_hours`, `?include_carriers` |
| `GET` | `/ticks` | `?from`, `?to` — includes `source` and `confidence` |
| `GET` | `/ticks/{id}/attribution` | `?system`, `?faction` — observed delta, explained, residual |
| `GET` | `/me` | Identity, memberships, roles, bound CMDRs |

### Management (session or scoped token; role-checked)

*Status (Phase 8):* the read and ingest tables above are implemented. This table is **not** part of v1's JSON surface — 06-PLAN.md's Phase 8 scope is "read endpoints, OpenAPI, token management UI", and every action here has a CSRF-protected page that does it (`FR-UI-07`). The rows stay as the specification of the shape they will take.

| Method | Path | Min role |
|---|---|---|
| `POST` / `DELETE` | `/squadrons/{slug}/systems` | officer |
| `POST` | `/squadrons/{slug}/invitations` | officer (`pilot` only) / admiral (`officer`) |
| `PATCH` | `/squadrons/{slug}/members/{user_id}` | officer (block pilot) / admiral (role change) |
| `POST` / `DELETE` | `/squadrons` | admiral |
| `POST` / `DELETE` | `/me/tokens` | pilot — **session only, not available to a bearer token** (`D-34`). A token that mints tokens turns one leaked plugin credential into permanent read access that revoking it would not undo |
| `GET` | `/audit` | officer (own squadron) / admin (all) |
| `POST` | `/admin/reprocess`, `/admin/purge-raw` | admin |

### Ops

`GET /healthz` → `{db, redis, eddn: {connected, last_message_age_s}, edsm: {last_poll_at}, queue_depth, parse_failure_rate_1h}`
`GET /api/v1/openapi.json` → OpenAPI schema (`FR-API-04`)

---

## Pagination and shape

Cursor pagination (`?cursor=`, `limit` ≤ 200) on every list — including `/systems`, whose `?page` above is this, not a page number. *Implementation note (Phase 8):* the cursor is keyset wherever the sort key is stored (a tick id, a faction id). `/systems` is the exception and carries a position, because its two sortable columns — home-faction influence and data age — are computed per request from resolved observations and so exist in no index; the monitored set is bounded by design (`NFR-PERF-01`), so the list is resolved once and paged in memory. A cursor the server did not issue is refused rather than treated as page one. Envelope:

```json
{"data": [...], "next_cursor": "...", "meta": {"squadron": "upf", "generated_at": "2026-09-04T12:00:00Z"}}
```

Every object carrying observed data also carries `observed_at`, `source`, and `age_seconds` so any client can apply its own staleness rule (`FR-UI-05`).
