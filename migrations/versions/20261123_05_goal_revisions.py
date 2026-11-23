"""Keep immutable versions of Nutrition's manual targets."""

from alembic import op
import sqlalchemy as sa


revision = "20261123_05"
down_revision = "20261123_04"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "nutrition_goal_revisions",
        sa.Column("app_user_id", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("kcal", sa.Numeric(9, 3), nullable=False),
        sa.Column("protein", sa.Numeric(9, 3), nullable=False),
        sa.Column("fat", sa.Numeric(9, 3), nullable=False),
        sa.Column("carb", sa.Numeric(9, 3), nullable=False),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("app_user_id", "revision"),
        sa.UniqueConstraint("app_user_id", "id"),
    )


def downgrade():
    op.drop_table("nutrition_goal_revisions")
