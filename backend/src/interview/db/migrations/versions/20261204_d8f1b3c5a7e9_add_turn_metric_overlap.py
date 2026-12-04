"""Record whether the interviewer talked over the candidate in each voice turn.

Revision ID: d8f1b3c5a7e9
Revises: c4e7a2b9d1f3
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8f1b3c5a7e9"
down_revision: str | Sequence[str] | None = "c4e7a2b9d1f3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "turn_metrics",
        sa.Column("overlap", sa.Boolean(), server_default="false", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("turn_metrics", "overlap")
