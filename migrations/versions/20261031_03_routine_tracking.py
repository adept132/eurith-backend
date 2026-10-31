"""Retain metric configuration in reusable routine structure."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = '20261031_03'
down_revision = '20261031_02'
branch_labels = depends_on = None

def upgrade():
    op.add_column('workout_routine_exercises', sa.Column('tracking_prescription', JSONB(none_as_null=True), nullable=True))

def downgrade():
    # Preserve historical configuration; disabling writers is the rollback.
    pass
