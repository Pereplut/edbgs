# Runbook — running a migration

Implements the "documented read-only maintenance mode covers migrations" half
of `NFR-OPS-07`, and Phase 9's acceptance bullet: "Maintenance mode serves a
read-only notice while a migration runs, and ingestion resumes from the
plugin spool afterwards without loss."

Everything runs from the repository root on the deployment host.

---

## What maintenance mode does

- **Reads keep working.** `GET` and `HEAD` are served, with a banner on every
  page saying the site is read-only.
- **Writes are refused** with `503` and `Retry-After: 120` — forms, uploads,
  and the `/api/v1` ingest endpoints alike.
- **`/healthz` stays up**, so the external check (`NFR-OPS-06`) does not
  alert through planned work.
- **The EDMC plugin spools and replays by itself.** `503` is what its
  classifier already treats as retryable (`D-37`), so a batch sent mid-
  migration is kept on the pilot's machine and sent again afterwards.
  Nothing is lost and nobody needs to re-upload.

It does **not** stop the `worker` or `eddn` processes. Those write to the
database on their own schedule and the procedure below stops them explicitly.

---

## 1. Back up first

```sh
./scripts/backup.sh
```

Non-negotiable for a migration that is not trivially reversible. See
[`RUNBOOK-backup-restore.md`](RUNBOOK-backup-restore.md).

## 2. Close for writes

```sh
docker compose exec web python -m edbgs.cli maintenance-on
```

Or, equivalently, straight at Redis:

```sh
docker compose exec redis redis-cli set edbgs:maintenance 1
```

Check it took:

```sh
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://localhost/login
# 503
curl -s -o /dev/null -w '%{http_code}\n' https://localhost/healthz
# 200
```

## 3. Stop the writers

```sh
docker compose stop worker eddn
```

`web` stays up — it is what serves the notice. The worker and the subscriber
have to go, because a job that writes through a half-migrated schema is the
failure maintenance mode exists to prevent, and neither of them reads the
flag.

## 4. Run the migration

```sh
docker compose exec web python -m alembic upgrade head
```

**Do not** run `docker compose up -d web` to pick up a new image here: `web`
runs `alembic upgrade head` on start, so recreating it runs the migration
*and* clears nothing — but it also drops the maintenance banner for the
seconds it is restarting, and a deploy is a different procedure from a
migration. Deploy after step 6.

If the migration fails, it is in a transaction and has rolled back
(`alembic` runs each revision transactionally on Postgres). Stay closed,
diagnose, and do not reopen with the schema half-moved — check
`alembic current` against `alembic heads`.

## 5. Restart the writers

```sh
docker compose up -d worker eddn
```

## 6. Reopen

```sh
docker compose exec web python -m edbgs.cli maintenance-off
```

Confirm:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://localhost/
# 200, and no read-only banner on the page
```

Within one plugin batch interval (30 s, or 200 lines) the spooled batches
replay on their own. Watch them arrive:

```sh
docker compose logs -f web | grep ingest
```

---

## If something goes wrong

**The site is stuck in maintenance and the CLI will not run** — clear the key
directly:

```sh
docker compose exec redis redis-cli del edbgs:maintenance
```

**Redis is down and the site is in maintenance** — it is not. The flag fails
open by design (`D-37`): if Redis cannot be read, requests are served
normally. A mode that could not be switched off because the thing holding the
switch was down would be a trap with no exit.

**`EDBGS_MAINTENANCE_MODE=true` is set in `.env`** — that is the static
override and it wins over the Redis key, so `maintenance-off` appears to do
nothing. It exists for bringing a deployment up already closed; remove it
from `.env` and recreate `web`.

**A migration that changes what the pages read** — read-only mode does not
protect against that: the pages keep querying through the change. Stop `web`
too for the duration and accept the outage:

```sh
docker compose stop web worker eddn
docker compose run --rm web python -m alembic upgrade head
docker compose up -d web worker eddn
```

The plugin still loses nothing — an unreachable server is the same "try
later" to it as a `503`.
