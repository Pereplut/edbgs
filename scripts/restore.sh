#!/usr/bin/env sh
#
# Restore an encrypted backup into a database (NFR-OPS-02, NFR-PRIV-04).
#
#   ./scripts/restore.sh backups/edbgs-20261031T120000Z.sql.gpg edbgs_restored
#
# The second argument is the target database and is **required**: there is no
# default, and in particular the default is not the live one. A restore
# script that overwrites production when you forget an argument is a loaded
# gun, and the one time you run it is the one time you are already having a
# bad day. The runbook restores into a new database and then swaps.
#
# Refuses a target that already exists unless EDBGS_RESTORE_FORCE=1, for the
# same reason.
#
# Plaintext never touches the disk here either: gpg decrypts into a pipe
# straight to psql.
#
# `ON_ERROR_STOP=1` matters more than it looks. Without it psql reports
# success having skipped every statement it could not run, which on a
# restore means a database that exists, answers queries, and is missing
# constraints — exactly the failure the "identical page output" acceptance
# check is meant to catch, discovered months later instead.

set -eu
# shellcheck disable=SC3040
if ! (set -o pipefail) 2>/dev/null; then
    echo "error: this shell has no 'set -o pipefail'; run with bash, dash or ash." >&2
    exit 1
fi
# shellcheck disable=SC3040
set -o pipefail

REPO_ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$REPO_ROOT"

ARCHIVE=${1:-}
TARGET=${2:-}

if [ -z "$ARCHIVE" ] || [ -z "$TARGET" ]; then
    echo "usage: $0 <backup.sql.gpg> <target-database>" >&2
    echo "  e.g. $0 backups/edbgs-20261031T120000Z.sql.gpg edbgs_restored" >&2
    exit 64
fi

: "${POSTGRES_USER:=edbgs}"
: "${EDBGS_BACKUP_PASSPHRASE_FILE:=/etc/edbgs/backup.passphrase}"
: "${EDBGS_COMPOSE:=docker compose}"
: "${EDBGS_RESTORE_FORCE:=0}"

[ -r "$ARCHIVE" ] || { echo "error: cannot read $ARCHIVE" >&2; exit 1; }
[ -r "$EDBGS_BACKUP_PASSPHRASE_FILE" ] || {
    echo "error: cannot read passphrase file: $EDBGS_BACKUP_PASSPHRASE_FILE" >&2
    exit 1
}

psql_as() {
    $EDBGS_COMPOSE exec -T postgres psql -U "$POSTGRES_USER" "$@"
}

EXISTS=$(psql_as -d postgres -tAc \
    "select 1 from pg_database where datname = '$TARGET'" | tr -d '[:space:]')

if [ "$EXISTS" = "1" ] && [ "$EDBGS_RESTORE_FORCE" != "1" ]; then
    echo "error: database '$TARGET' already exists." >&2
    echo "       Restore into a new database and swap (see the runbook), or" >&2
    echo "       set EDBGS_RESTORE_FORCE=1 to drop and recreate '$TARGET'." >&2
    exit 1
fi

if [ "$EXISTS" = "1" ]; then
    echo "Dropping and recreating $TARGET (EDBGS_RESTORE_FORCE=1) ..."
    psql_as -d postgres -q -c "DROP DATABASE \"$TARGET\""
fi

echo "Creating $TARGET ..."
psql_as -d postgres -q -c "CREATE DATABASE \"$TARGET\""

echo "Decrypting and restoring into $TARGET ..."
# The dump recreates `btree_gist` itself (`CREATE EXTENSION IF NOT EXISTS`),
# so nothing needs installing first — but only because the application's
# role is the database superuser in this deployment. On a managed Postgres
# where it is not, the extension must be created by an admin before this
# runs; the runbook says so.
if ! gpg --batch --quiet --decrypt \
        --passphrase-file "$EDBGS_BACKUP_PASSPHRASE_FILE" "$ARCHIVE" \
    | psql_as -d "$TARGET" -v ON_ERROR_STOP=1 -q
then
    echo "error: restore failed. '$TARGET' is left in place for inspection;" >&2
    echo "       it is incomplete and must not be used." >&2
    exit 1
fi

echo "Checking what landed ..."
psql_as -d "$TARGET" -tAc "
select 'alembic_version: '||version_num from alembic_version
union all select 'tables: '||count(*) from information_schema.tables
    where table_schema='public'
union all select 'raw_event partitions: '||count(*) from pg_inherits i
    join pg_class p on p.oid=i.inhparent where p.relname='raw_event'
union all select 'extensions: '||string_agg(extname, ',' order by extname)
    from pg_extension"

echo "OK: restored $ARCHIVE into $TARGET"
echo "Compare these against the source before swapping (runbook section 4)."
