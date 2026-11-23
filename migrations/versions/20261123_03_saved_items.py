"""Persist Nutrition dishes, routines, and daily occurrences."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261123_03"
down_revision = "20261123_02"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "nutrition_saved_items",
        sa.Column("app_user_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("app_user_id", "kind", "id"),
    )


def downgrade():
    op.drop_table("nutrition_saved_items")
