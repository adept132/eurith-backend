from alembic import op
import sqlalchemy as sa

revision = "20261202_01_social_profiles"
down_revision = "20261202_01_catalog_reports"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "social_profiles",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("app_user_id", sa.BigInteger(), sa.ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("nickname", sa.Text(), nullable=False),
        sa.Column("avatar", sa.LargeBinary(), nullable=True),
    )


def downgrade():
    op.drop_table("social_profiles")
