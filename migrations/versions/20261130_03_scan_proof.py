"""Bind a catalog confirmation to the original scan generation."""

from alembic import op
import sqlalchemy as sa


revision = "20261130_03_scan_proof"
down_revision = "20261130_02_scan_media"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("nutrition_scan_attempts", sa.Column("photos_managed", sa.Boolean(),
                                                       nullable=False, server_default=sa.false()))
    op.add_column("nutrition_shared_catalog_confirmations", sa.Column("epoch", sa.Uuid()))


def downgrade():
    op.drop_column("nutrition_shared_catalog_confirmations", "epoch")
    op.drop_column("nutrition_scan_attempts", "photos_managed")
