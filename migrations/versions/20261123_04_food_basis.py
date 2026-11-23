"""Preserve label bases and diary quantities in their original units."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261123_04"
down_revision = "20261123_03"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("nutrition_foods", sa.Column("details", JSONB(), nullable=True))
    op.alter_column("nutrition_meal_lines", "quantity_g", existing_type=sa.Numeric(9, 3), nullable=True)


def downgrade():
    op.alter_column("nutrition_meal_lines", "quantity_g", existing_type=sa.Numeric(9, 3), nullable=False)
    op.drop_column("nutrition_foods", "details")
