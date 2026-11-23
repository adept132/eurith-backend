"""Add grouped restaurant menus and immutable nutrition source variants."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261123_10"
down_revision = "20261123_09"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "nutrition_restaurant_cards",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("chain", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("search_name", sa.Text(), nullable=False),
        sa.Column("search_text", sa.Text(), nullable=False),
    )
    op.create_table(
        "nutrition_restaurant_variants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("card_id", sa.Uuid(), sa.ForeignKey("nutrition_restaurant_cards.id"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("food", JSONB(), nullable=False),
        sa.Column("source_row", JSONB(), nullable=False),
        sa.Column("default_quantity", sa.Text()),
    )
    op.create_index("ix_nutrition_restaurant_variants_card_id", "nutrition_restaurant_variants", ["card_id"])


def downgrade():
    op.drop_table("nutrition_restaurant_variants")
    op.drop_table("nutrition_restaurant_cards")
