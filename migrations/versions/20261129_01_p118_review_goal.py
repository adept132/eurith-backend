"""Persist the immutable review goal snapshot of a training block."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261129_01_p118_review_goal"
down_revision = "20261125_01_p112_merge"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("training_blocks", sa.Column("review_goal_snapshot", JSONB(), nullable=True),
                  if_not_exists=True)


def downgrade():
    op.drop_column("training_blocks", "review_goal_snapshot")
