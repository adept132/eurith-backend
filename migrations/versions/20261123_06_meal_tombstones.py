"""Keep deleted meal identities and revision routine occurrences."""

from alembic import op
import sqlalchemy as sa


revision = "20261123_06"
down_revision = "20261123_05"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("nutrition_meals", sa.Column("deleted", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.add_column("nutrition_saved_items", sa.Column("revision", sa.Integer(), server_default="1", nullable=False))


def downgrade():
    if op.get_bind().execute(sa.text("SELECT EXISTS (SELECT 1 FROM nutrition_meals WHERE deleted)")).scalar_one():
        raise RuntimeError("cannot downgrade with deleted Nutrition meals")
    op.drop_column("nutrition_saved_items", "revision")
    op.drop_column("nutrition_meals", "deleted")
