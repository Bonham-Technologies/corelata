"""discovery.kind, .reports and .changes, run.change_check: checks of new sources (CRL-317)

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-29 12:00:00.000000

A discovery can check new sources against the project's accepted reports: `kind` says which it is
(every discovery made before reads as `statements`), `reports` holds the accepted reports it was
given and `changes` what it found, both NULL for a statements discovery and until a check
completes. `run.change_check` is the copy of the check an update run came from, NULL for every
other run. A constant default and nullable columns without one, so no row is rewritten. Add-only.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "discovery", sa.Column("kind", sa.Text(), server_default="statements", nullable=False)
    )
    for table, column in (
        ("discovery", "reports"),
        ("discovery", "changes"),
        ("run", "change_check"),
    ):
        op.add_column(
            table, sa.Column(column, postgresql.JSONB(astext_type=sa.Text()), nullable=True)
        )


def downgrade() -> None:
    op.drop_column("run", "change_check")
    op.drop_column("discovery", "changes")
    op.drop_column("discovery", "reports")
    op.drop_column("discovery", "kind")
