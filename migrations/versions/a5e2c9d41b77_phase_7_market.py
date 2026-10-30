"""phase 7: market

Creates `commodity`, `market_state` and `market_item` (04-DATA-MODEL.md
"Market"), implementing `FR-MKT-01`, `FR-MKT-02`, `FR-MKT-03` and `FR-MKT-05`.

Three things worth reading before changing this:

- **`market_state` is keyed by `market_id` alone.** That is the schema
  enforcing `FR-MKT-02` and `D-10` — latest snapshot only — rather than
  application code remembering to delete the previous one. Price history,
  if it is ever wanted, is a new insert-only `market_item_history` table and
  none of the read paths change.
- **`market_item` has no surrogate key.** `(market_id, commodity_id)` is the
  identity of a market line, and giving it an `id` would permit two rows for
  the same commodity at the same station, which the delete-and-reinsert
  write path would then silently double.
- **Both item indexes are partial.** `FR-MKT-05` asks who buys and who sells
  a commodity. A station with no demand is not an answer to "who buys", so
  the index that serves that question excludes it; the alternative is an
  index over every market line in the database to answer a question about a
  few hundred of them.

`market_source` is a narrower enum than `observation_source`: EDSM publishes
no market data, so a third member would be a state the code must handle and
the galaxy can never produce.

Revision ID: a5e2c9d41b77
Revises: c4a1f60b93e7
Create Date: 2026-09-13
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a5e2c9d41b77"
down_revision: str | None = "c4a1f60b93e7"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

# Created once, explicitly, before the tables that reference it. The column
# definitions below use `create_type=False` so `op.create_table` does not
# emit a second `CREATE TYPE` for the same name.
market_source = postgresql.ENUM(
    "journal", "eddn", name="market_source", create_type=False
)


def upgrade() -> None:
    market_source.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "commodity",
        # The game's own numeric id, not a surrogate: it is stable across
        # locales and across renames, which is the whole point of keying on
        # it rather than on the name (`D-14`, domain rule 11).
        sa.Column("id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("symbol", sa.String(length=120), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=True),
        sa.Column("category_symbol", sa.String(length=120), nullable=True),
        sa.Column("category", sa.String(length=120), nullable=True),
        sa.Column(
            "is_rare", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_commodity")),
        sa.UniqueConstraint("symbol", name=op.f("uq_commodity_symbol")),
    )
    op.create_index("ix_commodity_name", "commodity", ["name"], unique=False)

    op.create_table(
        "market_state",
        sa.Column("market_id", sa.BigInteger(), autoincrement=False, nullable=False),
        # The moment the *game* wrote the file, never the moment we received
        # it: an upload of yesterday's Market.json must not displace a
        # snapshot taken this morning (`FR-MKT-02`).
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "source",
            postgresql.ENUM("journal", "eddn", name="market_source", create_type=False),
            nullable=False,
        ),
        sa.Column("cmdr_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "item_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["cmdr_id"],
            ["cmdr.id"],
            name=op.f("fk_market_state_cmdr_id_cmdr"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["market_id"],
            ["station.market_id"],
            name=op.f("fk_market_state_market_id_station"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("market_id", name=op.f("pk_market_state")),
    )

    op.create_table(
        "market_item",
        sa.Column("market_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("commodity_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column(
            "buy_price", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "sell_price", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "mean_price", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("stock", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("demand", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("stock_bracket", sa.SmallInteger(), nullable=True),
        sa.Column("demand_bracket", sa.SmallInteger(), nullable=True),
        sa.Column(
            "is_producer", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "is_consumer", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["commodity_id"],
            ["commodity.id"],
            name=op.f("fk_market_item_commodity_id_commodity"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["market_id"],
            ["market_state.market_id"],
            name=op.f("fk_market_item_market_id_market_state"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "market_id", "commodity_id", name=op.f("pk_market_item")
        ),
    )
    op.create_index(
        "ix_market_item_commodity_id_demand",
        "market_item",
        ["commodity_id", sa.text("demand DESC")],
        unique=False,
        postgresql_where=sa.text("demand > 0"),
    )
    op.create_index(
        "ix_market_item_commodity_id_stock",
        "market_item",
        ["commodity_id", sa.text("stock DESC")],
        unique=False,
        postgresql_where=sa.text("stock > 0"),
    )


def downgrade() -> None:
    op.drop_index("ix_market_item_commodity_id_stock", table_name="market_item")
    op.drop_index("ix_market_item_commodity_id_demand", table_name="market_item")
    op.drop_table("market_item")
    op.drop_table("market_state")
    op.drop_index("ix_commodity_name", table_name="commodity")
    op.drop_table("commodity")
    market_source.drop(op.get_bind(), checkfirst=True)
