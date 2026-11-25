"""Store circuit definitions, attempts and position facts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261124_01_p112_circuits"
down_revision = "20261102_05_p116_release"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workout_routines", sa.Column("circuit_blocks", postgresql.JSONB(), nullable=True))
    op.add_column("workout_plans", sa.Column("circuit_blocks", postgresql.JSONB(), nullable=True))
    op.add_column("workout_sessions", sa.Column("circuit_blocks", postgresql.JSONB(), nullable=True))
    op.add_column("workout_sessions", sa.Column("circuit_attempts", postgresql.JSONB(), nullable=True))
    op.add_column("workout_session_sets", sa.Column("circuit_attempt_id", sa.String(80), nullable=True))
    op.add_column("workout_session_sets", sa.Column("circuit_fact", postgresql.JSONB(), nullable=True))


def downgrade():
    op.drop_column("workout_session_sets", "circuit_fact")
    op.drop_column("workout_session_sets", "circuit_attempt_id")
    op.drop_column("workout_sessions", "circuit_attempts")
    op.drop_column("workout_sessions", "circuit_blocks")
    op.drop_column("workout_plans", "circuit_blocks")
    op.drop_column("workout_routines", "circuit_blocks")
