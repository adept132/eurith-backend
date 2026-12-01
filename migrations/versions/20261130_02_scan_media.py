"""Store private, expiring Nutrition label scan photos and catalog review decisions."""

from alembic import op
import sqlalchemy as sa


revision = "20261130_02_scan_media"
down_revision = "20261130_01_nutrition_reset"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "nutrition_scan_media",
        sa.Column("app_user_id", sa.BigInteger(), sa.ForeignKey("app_users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("epoch", sa.Uuid(), primary_key=True),
        sa.Column("scan_id", sa.Uuid(), primary_key=True),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("saved_at", sa.DateTime(timezone=True)),
        sa.Column("name", sa.String(160)),
        sa.Column("original", sa.LargeBinary()),
        sa.Column("nutrition_fragment", sa.LargeBinary()),
        sa.Column("identity_fragment", sa.LargeBinary()),
        sa.Column("extra_identity_fragment", sa.LargeBinary()),
    )
    op.create_index("ix_nutrition_scan_media_expiry", "nutrition_scan_media", ["expires_at"])
    table = "nutrition_shared_catalog_variants"
    op.add_column(table, sa.Column("basis_kind", sa.String(12)))
    op.add_column(table, sa.Column("printed_energy_joules", sa.Numeric(24, 10)))
    op.add_column(table, sa.Column("review_status", sa.String(32)))
    op.add_column(table, sa.Column("reviewed_at", sa.DateTime(timezone=True)))
    op.add_column(table, sa.Column("reviewed_by", sa.String(128)))


def downgrade():
    table = "nutrition_shared_catalog_variants"
    for name in ("reviewed_by", "reviewed_at", "review_status", "printed_energy_joules", "basis_kind"):
        op.drop_column(table, name)
    op.drop_index("ix_nutrition_scan_media_expiry", table_name="nutrition_scan_media")
    op.drop_table("nutrition_scan_media")
