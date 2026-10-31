#!/usr/bin/env sh
#
# Encrypted database backup (NFR-OPS-02, NFR-PRIV-04).
#
# One command, as `NFR-OPS-02` asks for:
#
#   ./scripts/backup.sh
#
# Writes `backups/edbgs-<UTC timestamp>.sql.gpg` and verifies it before
# reporting success. See `docs/RUNBOOK-backup-restore.md` for the whole
# procedure, including restore.
#
# Three properties this script exists to guarantee, none of which a bare
# `pg_dump | gpg` gives you:
#
# 1. **Plaintext never touches the disk.** The dump goes straight into gpg
#    over a pipe. `NFR-PRIV-04` requires backups encrypted at rest, and a
#    plaintext temp file that is deleted afterwards was still at rest while
#    it existed — on a VPS, in a snapshot, possibly in a filesystem that
#    never truly overwrote it.
#
# 2. **A failed dump does not produce a "successful" backup.** This is the
#    real trap in the obvious one-liner: pipe `pg_dump` into `gpg` and if
#    `pg_dump` dies halfway, gpg cheerfully encrypts the truncated output and
#    exits 0. You get a file of plausible size that restores into a
#    silently-incomplete database. `pipefail` catches the dump's status, and
#    the output is deleted rather than left to be trusted later.
#
# 3. **The backup is verified, not assumed.** The file is decrypted and
#    checked for pg_dump's own end-of-dump marker. An unverified backup is
#    not a backup; it is a belief about a file.
#
# The passphrase is read from a file, never passed as an argument: `ps` is
# world-readable on a normal host, so a passphrase in argv is a passphrase in
# the process list (`NFR-SEC-01`, "no secret ever logged").

set -eu
# `pipefail` is not in POSIX sh but every shell that matters has it, and
# point 2 above depends on it entirely. Enabled only if available, with a
# loud refusal otherwise rather than a silent downgrade to a broken backup.
# shellcheck disable=SC3040
if ! (set -o pipefail) 2>/dev/null; then
    echo "error: this shell has no 'set -o pipefail'; run with bash, dash or ash." >&2
    echo "       Without it, a failed pg_dump would still produce an encrypted file." >&2
    exit 1
fi
# shellcheck disable=SC3040
set -o pipefail

REPO_ROOT=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
cd "$REPO_ROOT"

: "${POSTGRES_USER:=edbgs}"
: "${POSTGRES_DB:=edbgs}"
: "${EDBGS_BACKUP_DIR:=backups}"
: "${EDBGS_BACKUP_PASSPHRASE_FILE:=/etc/edbgs/backup.passphrase}"
: "${EDBGS_COMPOSE:=docker compose}"

if [ ! -r "$EDBGS_BACKUP_PASSPHRASE_FILE" ]; then
    echo "error: cannot read passphrase file: $EDBGS_BACKUP_PASSPHRASE_FILE" >&2
    echo "       Create it (chmod 600) or set EDBGS_BACKUP_PASSPHRASE_FILE." >&2
    echo "       See docs/RUNBOOK-backup-restore.md section 1." >&2
    exit 1
fi

command -v gpg >/dev/null 2>&1 || {
    echo "error: gpg is not installed. apt install gnupg" >&2
    exit 1
}

STAMP=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$EDBGS_BACKUP_DIR/edbgs-$STAMP.sql.gpg"
mkdir -p "$EDBGS_BACKUP_DIR"

# 0077: the backup is personal data under `NFR-PRIV-04`. Readable by its
# owner and nobody else, set before the file exists rather than chmod-ed
# after, which would leave a window.
umask 0077

echo "Dumping $POSTGRES_DB and encrypting to $OUT ..."

# `--no-owner --no-privileges`: the restore target is a fresh database whose
# roles need not match this host's, and the runbook restores as the
# application's own user. Without these, a restore on a differently-named
# role fails on every GRANT.
#
# Plain format, not custom: the restore is then `psql`, which is one tool
# fewer to get right at 3am, and the file greps and diffs like text. The
# trade-off is no selective table restore — `docs/RUNBOOK` says so.
if ! $EDBGS_COMPOSE exec -T postgres \
        pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
            --format=plain --no-owner --no-privileges \
    | gpg --batch --yes --symmetric --cipher-algo AES256 \
          --passphrase-file "$EDBGS_BACKUP_PASSPHRASE_FILE" \
          --output "$OUT"
then
    echo "error: backup failed; removing the partial file $OUT" >&2
    rm -f "$OUT"
    exit 1
fi

# Verify. pg_dump ends a complete plain dump with this line, so its absence
# means truncation even when every exit status was zero.
echo "Verifying $OUT ..."
if ! gpg --batch --quiet --decrypt \
        --passphrase-file "$EDBGS_BACKUP_PASSPHRASE_FILE" "$OUT" 2>/dev/null \
    | grep -q '^-- PostgreSQL database dump complete$'
then
    echo "error: $OUT does not decrypt to a complete dump; removing it." >&2
    rm -f "$OUT"
    exit 1
fi

BYTES=$(wc -c < "$OUT" | tr -d ' ')
echo "OK: $OUT ($BYTES bytes, verified)"
