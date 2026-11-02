"""Durable contextual assignment and replay evidence; no legacy backfill."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = '20261102_01'
down_revision = '20261031_05'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('workout_sessions', sa.Column('replacement_operations', postgresql.JSONB(none_as_null=True), nullable=True))
    op.add_column('workout_session_exercises', sa.Column('replacement_context', postgresql.JSONB(none_as_null=True), nullable=True))
    op.add_column('workout_session_exercises', sa.Column('source_plan_exercise_id', sa.Integer(), nullable=True))

def downgrade():
    op.drop_column('workout_session_exercises', 'source_plan_exercise_id')
    op.drop_column('workout_session_exercises', 'replacement_context')
    op.drop_column('workout_sessions', 'replacement_operations')
