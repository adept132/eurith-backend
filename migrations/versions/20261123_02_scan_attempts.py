"""Persist short-lived Nutrition scan attempt receipts."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261123_02"
down_revision = "20261122_01"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "nutrition_scan_attempts",
        sa.Column("app_user_id", sa.BigInteger(), nullable=False),
        sa.Column("epoch", sa.Uuid(), nullable=False),
        sa.Column("scan_id", sa.Uuid(), nullable=False),
        sa.Column("attempt_id", sa.Uuid(), nullable=False),
        sa.Column("jpeg_sha256", sa.String(64), nullable=False),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Integer(), nullable=True),
        sa.Column("result", JSONB(), nullable=True),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("app_user_id", "epoch", "scan_id", "attempt_id"),
    )
    op.create_index("ix_nutrition_scan_attempts_expires_at", "nutrition_scan_attempts", ["expires_at"])


def downgrade():
    op.drop_table("nutrition_scan_attempts")
