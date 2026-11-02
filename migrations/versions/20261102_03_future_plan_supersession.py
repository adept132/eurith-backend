"""Explicit future-plan supersession without changing historical references."""
from alembic import op
import sqlalchemy as sa
revision = '20261102_03'
down_revision = '20261102_02'
branch_labels = None
depends_on = None

def upgrade():
    op.add_column('workout_plans', sa.Column('future_replacement_plan_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_plan_future_replacement', 'workout_plans', 'workout_plans',
                         ['future_replacement_plan_id'], ['id'], ondelete='RESTRICT')

def downgrade():
    op.drop_constraint('fk_plan_future_replacement', 'workout_plans', type_='foreignkey')
    op.drop_column('workout_plans', 'future_replacement_plan_id')
