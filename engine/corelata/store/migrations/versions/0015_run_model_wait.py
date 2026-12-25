"""run.model_wait: the model server a run waits for (CRL-314)

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-25 11:00:00.000000

With `retry.outage_wait_s` set, the worker notes on a live run which model server it waits for and
since when, so the run page and `corelata status` can say so. `model_wait` is a nullable JSONB
object without a default: NULL on every existing run, read as waiting for none, so nothing is
rewritten or backfilled. Add-only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "run", sa.Column("model_wait", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("run", "model_wait")
