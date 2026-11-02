"""Nullable slot progression policy for future plan starts."""
from alembic import op
import sqlalchemy as sa
revision = '20261102_02'
down_revision = '20261102_01'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('workout_plan_exercises', sa.Column('progression_scheme', sa.String(40), nullable=True))

def downgrade():
    op.drop_column('workout_plan_exercises', 'progression_scheme')
