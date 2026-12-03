import sqlalchemy as sa
from alembic import op

revision = "20261202_03_social_groups"
down_revision = "20261202_02_social_invites"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "social_friendships",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("first_id", sa.Uuid(), sa.ForeignKey("social_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("second_id", sa.Uuid(), sa.ForeignKey("social_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("requested_by", sa.Uuid(), sa.ForeignKey("social_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("first_id", "second_id"),
        sa.CheckConstraint("first_id <> second_id AND (requested_by = first_id OR requested_by = second_id)"),
    )
    op.create_index("ix_social_friendships_first_id", "social_friendships", ["first_id"])
    op.create_index("ix_social_friendships_second_id", "social_friendships", ["second_id"])
    op.create_table(
        "social_groups",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.Uuid(), sa.ForeignKey("social_profiles.id", ondelete="SET NULL")),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("closed", sa.Boolean(), nullable=False),
        sa.Column("draft", sa.JSON()),
        sa.Column("draft_revision", sa.Uuid()),
    )
    op.create_index("ix_social_groups_owner_id", "social_groups", ["owner_id"])
    op.create_table(
        "social_memberships",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("group_id", sa.Uuid(), sa.ForeignKey("social_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("profile_id", sa.Uuid(), sa.ForeignKey("social_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("group_id", "profile_id"),
    )
    op.create_index("ix_social_memberships_profile_id", "social_memberships", ["profile_id"])
    op.create_table(
        "social_goals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("group_id", sa.Uuid(), sa.ForeignKey("social_groups.id", ondelete="CASCADE"), nullable=False),
        sa.Column("draft_revision", sa.Uuid(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("timezone", sa.String(128), nullable=False),
        sa.Column("default_target", sa.Integer(), nullable=False),
        sa.UniqueConstraint("group_id", "draft_revision"),
    )
    op.create_table(
        "social_goal_participants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("goal_id", sa.Uuid(), sa.ForeignKey("social_goals.id", ondelete="CASCADE"), nullable=False),
        sa.Column("membership_id", sa.Uuid(), sa.ForeignKey("social_memberships.id", ondelete="SET NULL")),
        sa.Column("target", sa.Integer(), nullable=False),
        sa.Column("met_at_late_departure", sa.Boolean()),
        sa.UniqueConstraint("goal_id", "membership_id"),
        sa.CheckConstraint("target BETWEEN 1 AND 7"),
    )
    op.create_index("ix_social_goal_participants_membership_id", "social_goal_participants", ["membership_id"])


def downgrade():
    for table in ("social_goal_participants", "social_goals", "social_memberships", "social_groups", "social_friendships"):
        op.drop_table(table)
