"""Track the most recent Nutrition reset for safe retries."""

from alembic import op
import sqlalchemy as sa


revision = "20261130_01_nutrition_reset"
down_revision = "20261130_04_physical_goal"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("nutrition_sync_states", sa.Column("reset_from_epoch", sa.Uuid(), nullable=True))
    op.add_column("nutrition_sync_states", sa.Column("last_reset_operation_id", sa.Uuid(), nullable=True))


def downgrade():
    op.drop_column("nutrition_sync_states", "last_reset_operation_id")
    op.drop_column("nutrition_sync_states", "reset_from_epoch")
