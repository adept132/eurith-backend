"""Add common birth date and first-slice Nutrition persistence."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261122_01"
down_revision = "20261102_05_p116_release"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('app_user_profiles', sa.Column('birth_date', sa.Date(), nullable=True))
    op.add_column('app_user_profiles', sa.Column('birth_date_revision', sa.Integer(), server_default=sa.text('0'), nullable=False))
    op.create_table('nutrition_diary_days',
    sa.Column('diary_date', sa.Date(), nullable=False),
    sa.Column('revision', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'diary_date')
    )
    op.create_table('nutrition_events',
    sa.Column('seq', sa.BigInteger(), nullable=False),
    sa.Column('item_index', sa.Integer(), nullable=False),
    sa.Column('transaction_event_count', sa.Integer(), nullable=False),
    sa.Column('document', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'seq', 'item_index')
    )
    op.create_table('nutrition_foods',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('revision', sa.Integer(), server_default='1', nullable=False),
    sa.Column('name', sa.String(length=160), nullable=False),
    sa.Column('kcal', sa.Numeric(precision=9, scale=3), nullable=True),
    sa.Column('protein', sa.Numeric(precision=9, scale=3), nullable=True),
    sa.Column('fat', sa.Numeric(precision=9, scale=3), nullable=True),
    sa.Column('carb', sa.Numeric(precision=9, scale=3), nullable=True),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'id')
    )
    op.create_table('nutrition_meals',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('revision', sa.Integer(), server_default='1', nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('diary_date', sa.Date(), nullable=False),
    sa.Column('timezone', sa.String(length=64), nullable=False),
    sa.Column('category', sa.String(length=16), nullable=False),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'id')
    )
    op.create_table('nutrition_profiles',
    sa.Column('confirmed_birth_date_revision', sa.Integer(), nullable=True),
    sa.Column('mode', sa.String(length=24), nullable=True),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id')
    )
    op.create_table('nutrition_receipts',
    sa.Column('epoch', sa.Uuid(), nullable=False),
    sa.Column('operation_id', sa.Uuid(), nullable=False),
    sa.Column('request_hash', sa.String(length=64), nullable=False),
    sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'epoch', 'operation_id')
    )
    op.create_table('nutrition_snapshots',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('epoch', sa.Uuid(), nullable=False),
    sa.Column('seq', sa.BigInteger(), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('page_count', sa.Integer(), nullable=False),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'id')
    )
    op.create_table('nutrition_sync_states',
    sa.Column('epoch', sa.Uuid(), nullable=False),
    sa.Column('committed_seq', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id')
    )
    op.create_table('nutrition_meal_lines',
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.Column('meal_id', sa.Uuid(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('quantity_g', sa.Numeric(precision=9, scale=3), nullable=False),
    sa.Column('food_id', sa.Uuid(), nullable=False),
    sa.Column('food_revision', sa.Integer(), nullable=False),
    sa.Column('snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id', 'meal_id'], ['nutrition_meals.app_user_id', 'nutrition_meals.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'meal_id', 'position')
    )
    op.create_table('nutrition_snapshot_pages',
    sa.Column('app_user_id', sa.BigInteger(), nullable=False),
    sa.Column('snapshot_id', sa.Uuid(), nullable=False),
    sa.Column('page', sa.Integer(), nullable=False),
    sa.Column('documents', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.ForeignKeyConstraint(['app_user_id', 'snapshot_id'], ['nutrition_snapshots.app_user_id', 'nutrition_snapshots.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('app_user_id', 'snapshot_id', 'page')
    )


def downgrade():
    op.drop_table('nutrition_snapshot_pages')
    op.drop_table('nutrition_meal_lines')
    op.drop_table('nutrition_sync_states')
    op.drop_table('nutrition_snapshots')
    op.drop_table('nutrition_receipts')
    op.drop_table('nutrition_profiles')
    op.drop_table('nutrition_meals')
    op.drop_table('nutrition_foods')
    op.drop_table('nutrition_events')
    op.drop_table('nutrition_diary_days')
    op.drop_column('app_user_profiles', 'birth_date_revision')
    op.drop_column('app_user_profiles', 'birth_date')
