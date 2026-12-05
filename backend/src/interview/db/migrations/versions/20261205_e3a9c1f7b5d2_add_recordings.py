"""Store one recording per voice session of an interview.

Revision ID: e3a9c1f7b5d2
Revises: d8f1b3c5a7e9
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e3a9c1f7b5d2"
down_revision: str | Sequence[str] | None = "d8f1b3c5a7e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "recordings",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("interview_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.String(300), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "start_ms >= 0 AND duration_ms >= 0", name=op.f("ck_recordings_non_negative")
        ),
        sa.ForeignKeyConstraint(
            ["interview_id", "user_id"],
            ["interviews.id", "interviews.user_id"],
            name=op.f("fk_recordings_interview_id_user_id_interviews"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recordings")),
        sa.UniqueConstraint("key", name=op.f("uq_recordings_key")),
    )
    op.create_index(op.f("ix_recordings_interview_id"), "recordings", ["interview_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_recordings_interview_id"), table_name="recordings")
    op.drop_table("recordings")
