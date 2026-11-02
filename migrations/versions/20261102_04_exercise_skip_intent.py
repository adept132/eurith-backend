"""Persist exercise skip intent without creating performance facts."""
from alembic import op
import sqlalchemy as sa
revision = '20261102_04'
down_revision = '20261102_03'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('workout_session_exercises', sa.Column('skip_remaining', sa.Boolean(), nullable=True))

def downgrade():
    op.drop_column('workout_session_exercises', 'skip_remaining')
