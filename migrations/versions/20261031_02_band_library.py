"""Reusable ordered band library and session availability.

Production rollback disables writes and retains physical history.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB
revision = '20261031_02'
down_revision = '20261031_01'
branch_labels = depends_on = None


def upgrade():
    op.create_table('band_sets',
        sa.Column('id', UUID(as_uuid=True), primary_key=True),
        sa.Column('app_user_id', sa.BigInteger(), sa.ForeignKey('app_users.id', ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(120), nullable=False),
        sa.Column('ownership', sa.String(16), nullable=False),
        sa.Column('gym_id', UUID(as_uuid=True), sa.ForeignKey('gym_profiles.id', ondelete='CASCADE')),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.Column('order_revision', sa.Integer(), nullable=False),
        sa.Column('deleted_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint("(ownership = 'personal' AND gym_id IS NULL) OR (ownership = 'gym' AND gym_id IS NOT NULL)", name='ck_band_set_ownership'),
        sa.CheckConstraint('revision > 0 AND order_revision > 0', name='ck_band_set_revision'))
    op.create_index('ix_band_sets_app_user_id', 'band_sets', ['app_user_id'])
    op.create_table('bands',
        sa.Column('id', UUID(as_uuid=True), primary_key=True),
        sa.Column('set_id', UUID(as_uuid=True), sa.ForeignKey('band_sets.id', ondelete='CASCADE'), nullable=False),
        sa.Column('label', sa.String(120), nullable=False),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('nominal_min_kg', sa.Float()), sa.Column('nominal_max_kg', sa.Float()),
        sa.Column('deleted_at', sa.DateTime(timezone=True)),
        sa.CheckConstraint('position >= 0', name='ck_band_position'),
        sa.CheckConstraint('(nominal_min_kg IS NULL OR nominal_min_kg >= 0) AND (nominal_max_kg IS NULL OR nominal_max_kg >= 0) AND (nominal_min_kg IS NULL OR nominal_max_kg IS NULL OR nominal_min_kg <= nominal_max_kg)', name='ck_band_nominal'))
    op.create_index('ix_bands_set_id', 'bands', ['set_id'])
    op.create_table('band_set_order_versions',
        sa.Column('set_id', UUID(as_uuid=True), sa.ForeignKey('band_sets.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('order_revision', sa.Integer(), primary_key=True),
        sa.Column('band_ids', JSONB(), nullable=False),
        sa.CheckConstraint('order_revision > 0', name='ck_band_order_revision'))
    op.create_table('band_availability_defaults',
        sa.Column('app_user_id', sa.BigInteger(), sa.ForeignKey('app_users.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('gym_id', UUID(as_uuid=True), sa.ForeignKey('gym_profiles.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('set_id', UUID(as_uuid=True), sa.ForeignKey('band_sets.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('default_bring', sa.Boolean(), nullable=False),
        sa.Column('revision', sa.Integer(), nullable=False),
        sa.CheckConstraint('revision > 0', name='ck_band_availability_revision'))
    op.add_column('workout_sessions', sa.Column('band_availability_overrides', JSONB(), nullable=False, server_default='{}'))


def downgrade():
    for table in ('band_sets', 'band_set_order_versions', 'band_availability_defaults'):
        if op.get_bind().execute(sa.text(f'SELECT EXISTS (SELECT 1 FROM {table})')).scalar():
            raise RuntimeError('Band history present; disable writes instead of downgrade')
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM workout_sessions WHERE band_availability_overrides <> '{}'::jsonb)")).scalar():
        raise RuntimeError('Session availability present; disable writes instead of downgrade')
    op.drop_column('workout_sessions', 'band_availability_overrides')
    for table in ('band_availability_defaults', 'band_set_order_versions', 'bands', 'band_sets'):
        op.drop_table(table)
