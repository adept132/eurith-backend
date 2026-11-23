"""Persist guided goal provenance and date explicit shared weigh-ins."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261123_07"
down_revision = "20261123_06"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("nutrition_goal_revisions", sa.Column("source", sa.String(16), nullable=True))
    op.add_column("nutrition_goal_revisions", sa.Column("program", JSONB(), nullable=True))
    op.add_column("user_anthropometry", sa.Column("explicit_weight", sa.Boolean(), nullable=True))
    op.add_column("user_anthropometry", sa.Column("observation_id", sa.Uuid(), nullable=True))
    op.add_column("user_anthropometry", sa.Column("measured_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("user_anthropometry", sa.Column("measured_timezone", sa.String(64), nullable=True))
    op.add_column("user_anthropometry", sa.Column("source_app", sa.String(16), nullable=True))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM nutrition_goal_revisions WHERE source IS NOT NULL) "
                                    "OR EXISTS (SELECT 1 FROM user_anthropometry WHERE source_app = 'nutrition')")).scalar_one():
        raise RuntimeError("cannot discard saved guided targets or shared measurement metadata")
    op.drop_column("user_anthropometry", "source_app")
    op.drop_column("user_anthropometry", "measured_timezone")
    op.drop_column("user_anthropometry", "measured_at")
    op.drop_column("user_anthropometry", "observation_id")
    op.drop_column("user_anthropometry", "explicit_weight")
    op.drop_column("nutrition_goal_revisions", "program")
    op.drop_column("nutrition_goal_revisions", "source")
