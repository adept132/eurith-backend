"""Optional confirmed finite scale on an existing owned physical setup."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
revision = '20261031_04'
down_revision = '20261031_03'
branch_labels = depends_on = None

def upgrade():
    op.add_column('gym_exercise_setups', sa.Column('load_values', JSONB(none_as_null=True), nullable=True))

def downgrade():
    # Preserve confirmed configuration; disabling writers is the rollback.
    pass
