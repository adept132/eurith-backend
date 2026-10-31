"""Explicit confirmed total additional loads at an owned place."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = '20261031_05'
down_revision = '20261031_04'
branch_labels = depends_on = None

def upgrade():
    op.add_column('exercise_equipment_preferences', sa.Column('added_loads', JSONB(none_as_null=True), nullable=True))

def downgrade():
    # Keep saved configuration; rollback disables creation, not preservation.
    pass
