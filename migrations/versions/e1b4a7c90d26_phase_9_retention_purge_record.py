"""phase 9: retention purge record

One table, `retention_purge`, implementing the recorded half of `FR-ING-12`
and what `FR-ING-14` reads to know its own limits.

The purge itself needs no schema: `raw_event` has been range-partitioned by
month since Phase 2 precisely so that discarding old data is `DROP TABLE` on
a child rather than a delete (04-DATA-MODEL.md, `edbgs.ingest.partitions`).
What *does* need storing is the consequence, because dropping a partition
destroys the evidence that it ever existed. Without a record, a reprocess
over a purged period would rebuild derived rows from an empty source and
report success, which is the worst available outcome: not an error, just
quietly wrong history.

`boundary` is the start of the oldest partition still retained after the
purge, **not** `now - retention_days` (`OQ-05`). Partitions are dropped
whole, so the oldest survivor generally begins before the nominal cutoff;
storing the cutoff would claim we no longer hold raw events we do hold, and
`FR-ING-14` would then refuse to reprocess periods it could.

Append-only by design — a later purge inserts a row with a newer boundary
and the current boundary is the newest of them. An `UPDATE` would discard the
history of an operation that cannot be undone.

Revision ID: e1b4a7c90d26
Revises: b83d5e1a7c42
Create Date: 2026-10-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e1b4a7c90d26"
down_revision = "b83d5e1a7c42"
branch_labels = None
depends_on = None

TABLE = "retention_purge"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column(
            "executed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        # SET NULL, not CASCADE: deleting the operator must not delete the
        # record of what they purged.
        sa.Column(
            "executed_by",
            sa.BigInteger(),
            sa.ForeignKey("user.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.Column("boundary", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "partitions_dropped",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default="[]",
        ),
        sa.Column("rows_dropped", sa.Integer(), nullable=False, server_default="0"),
    )
    # `current_boundary()` is a single `ORDER BY boundary DESC LIMIT 1` on
    # every page that marks a period non-reprocessable, so it gets an index
    # rather than a sort of the whole table.
    op.create_index(f"ix_{TABLE}_boundary", TABLE, ["boundary"], unique=False)


def downgrade() -> None:
    op.drop_index(f"ix_{TABLE}_boundary", table_name=TABLE)
    op.drop_table(TABLE)
