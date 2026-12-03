from alembic import op
import sqlalchemy as sa

revision = "20261202_02_social_invites"
down_revision = "20261202_01_social_profiles"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "social_invites",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("profile_id", sa.Uuid(), sa.ForeignKey("social_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_digest", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_social_invites_profile_id", "social_invites", ["profile_id"])


def downgrade():
    op.drop_table("social_invites")
