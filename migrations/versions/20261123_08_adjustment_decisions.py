"""Record Nutrition calorie and weekly-budget adjustment decisions."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = '20261123_08'
down_revision = '20261123_07'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'nutrition_adjustment_decisions',
        sa.Column('app_user_id', sa.BigInteger(), nullable=False),
        sa.Column('epoch', sa.Uuid(), nullable=False),
        sa.Column('proposal_id', sa.String(64), nullable=False),
        sa.Column('kind', sa.String(12), nullable=False),
        sa.Column('scope_date', sa.Date(), nullable=False),
        sa.Column('goal_revision', sa.Integer(), nullable=False),
        sa.Column('accepted', sa.Boolean(), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('proposal', JSONB(), nullable=False),
        sa.Column('evidence', JSONB(), nullable=False),
        sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('app_user_id', 'epoch', 'proposal_id'),
        sa.UniqueConstraint('app_user_id', 'epoch', 'kind', 'scope_date', name='uq_nutrition_adjustment_decision_scope'),
    )


def downgrade():
    op.drop_table('nutrition_adjustment_decisions')
