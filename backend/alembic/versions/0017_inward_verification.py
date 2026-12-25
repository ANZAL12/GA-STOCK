"""Add admin verification workflow columns to inward_batches

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-24 15:10:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "0017"
down_revision: Union[str, None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "inward_batches",
        sa.Column(
            "verification_status",
            sa.String(length=30),
            nullable=False,
            server_default="verified",
        ),
    )
    op.add_column(
        "inward_batches",
        sa.Column(
            "verified_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "inward_batches",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "inward_batches",
        sa.Column("rejection_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "inward_batches",
        sa.Column("pending_serials", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_index(
        "ix_inward_batches_verification_status",
        "inward_batches",
        ["verification_status"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_inward_batches_verification_status", table_name="inward_batches")
    op.drop_column("inward_batches", "pending_serials")
    op.drop_column("inward_batches", "rejection_reason")
    op.drop_column("inward_batches", "verified_at")
    op.drop_column("inward_batches", "verified_by_user_id")
    op.drop_column("inward_batches", "verification_status")
