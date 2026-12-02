"""Accept reports against published versions in the shared nutrition catalog."""

from alembic import op
import sqlalchemy as sa


revision = "20261202_01_catalog_reports"
down_revision = "20261201_01_training_review"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "nutrition_shared_catalog_reports",
        sa.Column("app_user_id", sa.BigInteger(), sa.ForeignKey("app_users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("variant_id", sa.Uuid(), sa.ForeignKey("nutrition_shared_catalog_variants.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_nutrition_catalog_reports_variant", "nutrition_shared_catalog_reports", ["variant_id"])


def downgrade():
    op.drop_table("nutrition_shared_catalog_reports")
