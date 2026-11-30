"""Add the optional shared physical goal and Nutrition's review state."""

from alembic import op
import sqlalchemy as sa


revision = "20261130_04_physical_goal"
down_revision = "20261129_01_p118_review_goal"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "shared_physical_goals",
        sa.Column("app_user_id", sa.BigInteger(), nullable=False),
        sa.Column("title", sa.String(120)),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["app_user_id"], ["app_users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("app_user_id"),
        sa.CheckConstraint("revision > 0", name="ck_shared_physical_goals_revision"),
    )
    op.add_column("nutrition_profiles", sa.Column("physical_goal_reviewed_revision", sa.Integer()))


def downgrade():
    op.drop_column("nutrition_profiles", "physical_goal_reviewed_revision")
    op.drop_table("shared_physical_goals")
