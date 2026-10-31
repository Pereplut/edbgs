# Runbook — backup and restore

Implements `NFR-OPS-02` (one documented `pg_dump` command restoring to a
working instance) and the backup half of `NFR-PRIV-04` (encrypted at rest,
and a documented restore *from* an encrypted dump).

**This runbook is self-contained.** The Phase 9 acceptance check is
"`pg_dump` → fresh instance → identical page output, following the runbook
only", so anything you need is below. If you find yourself consulting the
source to get through a restore, that is a bug in this file — fix it here.

Everything runs from the repository root on the deployment host.

---

## 1. One-time preparation

The backup is encrypted with a symmetric passphrase. Create it once, store it
somewhere that is **not** the backup disk — a passphrase kept beside the
ciphertext protects nobody.

```sh
sudo install -d -m 0700 /etc/edbgs
sudo sh -c 'head -c 32 /dev/urandom | base64 > /etc/edbgs/backup.passphrase'
sudo chmod 600 /etc/edbgs/backup.passphrase
```

Then record that passphrase in your password manager. **If you lose it the
backups are unrecoverable** — that is what "encrypted at rest" costs, and it
is the whole point.

`gnupg` must be installed on the host (`apt install gnupg`). It is not needed
inside any container.

Override the default locations with environment variables if you prefer:

| Variable | Default | Meaning |
|---|---|---|
| `EDBGS_BACKUP_PASSPHRASE_FILE` | `/etc/edbgs/backup.passphrase` | Symmetric passphrase |
| `EDBGS_BACKUP_DIR` | `backups` | Where archives are written |
| `POSTGRES_USER` / `POSTGRES_DB` | `edbgs` / `edbgs` | Must match `.env` |

---

## 2. Take a backup

One command:

```sh
./scripts/backup.sh
```

It writes `backups/edbgs-<UTC timestamp>.sql.gpg`, verifies it, and prints
the size. A failure prints why and leaves **no** file behind — see §7 for why
that matters more than it sounds.

The underlying command, if you ever need it by hand:

```sh
docker compose exec -T postgres \
    pg_dump -U edbgs -d edbgs --format=plain --no-owner --no-privileges \
  | gpg --batch --symmetric --cipher-algo AES256 \
        --passphrase-file /etc/edbgs/backup.passphrase \
        --output backups/edbgs-manual.sql.gpg
```

Note the pipe: the plaintext dump never touches the disk. Do not "simplify"
this into `pg_dump > dump.sql` followed by a separate encrypt step — that
file is personal data at rest for as long as it exists, which `NFR-PRIV-04`
does not permit, and deleting it afterwards does not un-write it.

### Schedule it

```
17 3 * * *  cd /srv/edbgs && ./scripts/backup.sh >> /var/log/edbgs-backup.log 2>&1
```

Prune old archives on whatever schedule your disk allows; the script never
deletes anything. Keep at least one archive older than your retention window
(`EDBGS_RAW_EVENT_RETENTION_DAYS`, 180 days) if you want to be able to go
back further than the purge job does.

---

## 3. Verify a backup without restoring it

`backup.sh` already does this on every run. To re-check an older archive:

```sh
gpg --batch --quiet --decrypt \
    --passphrase-file /etc/edbgs/backup.passphrase \
    backups/edbgs-20261031T030017Z.sql.gpg \
  | tail -1
```

A complete dump ends with exactly:

```
-- PostgreSQL database dump complete
```

Anything else means the archive is truncated. Treat it as absent.

---

## 4. Restore to a fresh instance

```sh
./scripts/restore.sh backups/edbgs-20261031T030017Z.sql.gpg edbgs_restored
```

The target database name is **required and is not the live one**. The script
refuses to overwrite an existing database unless you set
`EDBGS_RESTORE_FORCE=1`. Restore beside the live database, check it, then
swap — never restore over the only copy you have.

It prints what landed:

```
alembic_version: e1b4a7c90d26
tables: 35
raw_event partitions: 4
extensions: btree_gist,plpgsql
```

Compare those four lines against the live database:

```sh
docker compose exec -T postgres psql -U edbgs -d edbgs -tAc "
select 'alembic_version: '||version_num from alembic_version
union all select 'tables: '||count(*) from information_schema.tables
    where table_schema='public'
union all select 'raw_event partitions: '||count(*) from pg_inherits i
    join pg_class p on p.oid=i.inhparent where p.relname='raw_event'
union all select 'extensions: '||string_agg(extname, ',' order by extname)
    from pg_extension"
```

All four must match. The partition count and `btree_gist` are the two that a
careless dump loses — `raw_event` is range-partitioned and the `tick` table's
non-overlapping-window exclusion constraint needs the extension, so a restore
missing either looks fine until it does not.

Row counts, for a deeper check:

```sh
docker compose exec -T postgres psql -U edbgs -d edbgs_restored -tAc "
select relname||' = '||n_live_tup from pg_stat_user_tables
where n_live_tup > 0 order by relname"
```

### On "identical page output"

The acceptance criterion says identical page output, and it is worth being
precise about what that can mean: **the HTML is not byte-identical, and
should not be.** Two things differ on every request regardless of the
database:

- the CSRF token in every form (`NFR-SEC-02`) is a fresh random value;
- `/healthz` reports live ages and latencies.

A verified restore means the pages carry the same *data* — the same systems,
factions, influence values and tick history. When this procedure was last
exercised end to end, `/login` differed in exactly one line (its CSRF token)
and in nothing else, and `/healthz` matched in shape. Compare the figures on
a system page and the monitored-systems list; do not diff the raw HTML and
expect silence.

---

## 5. Swap the restored database in

```sh
docker compose stop web worker eddn
docker compose exec -T postgres psql -U edbgs -d postgres \
    -c 'ALTER DATABASE edbgs RENAME TO edbgs_broken' \
    -c 'ALTER DATABASE edbgs_restored RENAME TO edbgs'
docker compose up -d web worker eddn
curl -fsS http://localhost/healthz
```

Keep `edbgs_broken` until you are satisfied, then drop it. `web` runs
`alembic upgrade head` on start, so a restored database one migration behind
the deployed image catches up by itself — and a database *ahead* of the image
is the case to worry about, which is why §4 compares `alembic_version` first.

---

## 6. What the dump does and does not contain

**Contains** — everything in the `edbgs` database: all tables, the
`raw_event` partitions and their data, enum types, the `btree_gist`
extension, indexes, constraints, and the `alembic_version` row that says
which migration the data matches.

**Does not contain:**

- **Redis.** It holds the arq queue and the worker heartbeat, which are
  working state rather than records. Losing it loses any jobs that were
  queued and not yet run; an upload in flight must be re-uploaded. Nothing
  durable lives there, so there is deliberately nothing to restore — but do
  not read that as "Redis does not matter during an outage".
- **The plugin spool.** It lives on each pilot's own machine
  (`plugin/sich`), which is what makes a server outage lossless from the
  plugin's side: it replays when the server returns.
- **`.env`.** Secrets are not in the database and are not in the backup.
  Back it up separately and encrypted, or the restore gets you a database
  nothing can open.
- **Uploaded journal files.** Only the parsed, whitelisted, stripped events
  are stored (`NFR-PRIV-01`); the original files are never kept.

The dump is a *logical* backup, so it restores onto a different Postgres
patch version and a different architecture. A filesystem copy of the
`postgres_data` volume does not, and is not what this runbook uses.

---

## 7. Failure modes

**"this shell has no 'set -o pipefail'"** — run the script with `bash`,
`dash` or `ash`. The scripts refuse to proceed rather than continue without
it, because the one-liner's quiet failure mode is a pipe: if `pg_dump` dies
halfway, `gpg` encrypts the truncated output and exits 0, and you get a
plausible file that restores into a silently incomplete database. `pipefail`
is what notices.

**Backup reports "does not decrypt to a complete dump"** — the second,
independent guard: a dump that was truncated *and* exited 0 (a killed
container, a full disk) passes `pipefail` and fails this. The archive is
deleted. Fix the cause and re-run; do not keep the file.

**Restore fails partway** — the target database is left in place for
inspection and is incomplete. Drop it and start again; do not "fix it up".
`psql` runs with `ON_ERROR_STOP=1` precisely so a restore fails loudly
instead of skipping statements and reporting success.

**`CREATE EXTENSION` is refused** — the dump recreates `btree_gist` itself,
which works because the application's role is the database superuser in this
Compose deployment. On a managed Postgres where it is not, have an
administrator create the extension in the target database first, then
restore.

**Wrong passphrase** — gpg says `decryption failed: Bad session key`. There
is no recovery path. See §1.
