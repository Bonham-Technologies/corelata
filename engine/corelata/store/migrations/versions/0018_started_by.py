"""run.started_by, source.uploaded_by and stated_by: who asked for what (CRL-319)

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-30 14:00:00.000000

The signed-in user who started a run, uploaded a source and last changed what is stated about it;
`run_source.stated_by` keeps the last of these as it was when the run was queued, beside the
statement. Nullable columns only: NULL, as on every row made before this, reads as unknown.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = (
    ("run", "started_by"),
    ("source", "uploaded_by"),
    ("source", "stated_by"),
    ("run_source", "stated_by"),
)


def upgrade() -> None:
    for table, column in _COLUMNS:
        op.add_column(table, sa.Column(column, sa.Text(), nullable=True))


def downgrade() -> None:
    for table, column in reversed(_COLUMNS):
        op.drop_column(table, column)
