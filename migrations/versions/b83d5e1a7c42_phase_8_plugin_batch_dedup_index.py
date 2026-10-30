"""phase 8: index for plugin batch deduplication

One index, no new tables. Phase 8's server side is read endpoints and
ingest endpoints over the tables Phases 1-7 already created — `api_token`
has carried scopes and `last_used_at` since Phase 1 (`FR-AUTH-08`), and a
plugin batch is a `journal_file` row with `source = 'plugin'`, which
04-DATA-MODEL.md's enum has always allowed.

What is new is a *lookup*. `POST /api/v1/ingest/journal-lines` answers
`{accepted, duplicates}` (05-API.md), and the cheap half of that answer is
"have I already stored these exact bytes for this commander" (`D-32`).
Without an index that question is a sequential scan of `journal_file` on
every batch the plugin sends — once per 30 seconds per pilot, against a
table that grows for the life of the deployment.

**Not unique.** A unique `(cmdr_id, sha256)` would reject a legitimate
re-upload of a file, which 03-ARCHITECTURE.md Stage 2 deliberately allows:
a repeat upload short-circuits to per-event dedup rather than being
refused, because partial files exist in the wild. Uniqueness is already
enforced where it belongs, on `(cmdr_id, fileheader_timestamp, part)`.

Revision ID: b83d5e1a7c42
Revises: a5e2c9d41b77
Create Date: 2026-10-30
"""

from __future__ import annotations

from alembic import op

revision = "b83d5e1a7c42"
down_revision = "a5e2c9d41b77"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_journal_file_cmdr_id_sha256"


def upgrade() -> None:
    op.create_index(
        INDEX_NAME,
        "journal_file",
        ["cmdr_id", "sha256"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="journal_file")
