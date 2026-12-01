"""Add opt-in for the nutrition and training comparison."""

from alembic import op
import sqlalchemy as sa


revision = "20261201_01_training_review"
down_revision = "20261130_03_scan_proof"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("nutrition_profiles", sa.Column("training_review_enabled", sa.Boolean(),
                                                  nullable=False, server_default=sa.false()))
    op.add_column("nutrition_profiles", sa.Column("training_review_revision", sa.Integer(),
                                                  nullable=False, server_default="0"))


def downgrade():
    op.drop_column("nutrition_profiles", "training_review_revision")
    op.drop_column("nutrition_profiles", "training_review_enabled")
