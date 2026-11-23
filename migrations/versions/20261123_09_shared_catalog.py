"""Record shared Nutrition products, exact variants and distinct label confirmations."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision = '20261123_09'
down_revision = '20261123_08'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'nutrition_shared_catalog_products',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('barcode', sa.String(14)),
        sa.Column('brand_key', sa.Text()),
        sa.Column('name_key', sa.Text()),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('barcode'),
        sa.UniqueConstraint('brand_key', 'name_key', name='uq_nutrition_shared_product_name'),
    )
    op.create_table(
        'nutrition_shared_catalog_variants',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('product_id', sa.Uuid(), nullable=False),
        sa.Column('nutrient_key', sa.String(64), nullable=False),
        sa.Column('food', JSONB(), nullable=False),
        sa.Column('search_text', sa.Text(), nullable=False),
        sa.Column('published_at', sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(['product_id'], ['nutrition_shared_catalog_products.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('product_id', 'nutrient_key', name='uq_nutrition_shared_variant_nutrients'),
        sa.UniqueConstraint('product_id', 'id', name='uq_nutrition_shared_variant_product'),
    )
    op.create_index('uq_nutrition_shared_product_published', 'nutrition_shared_catalog_variants', ['product_id'],
                    unique=True, postgresql_where=sa.text('published_at IS NOT NULL'))
    op.create_table(
        'nutrition_shared_catalog_confirmations',
        sa.Column('app_user_id', sa.BigInteger(), nullable=False),
        sa.Column('product_id', sa.Uuid(), nullable=False),
        sa.Column('variant_id', sa.Uuid(), nullable=False),
        sa.Column('scan_id', sa.Uuid(), nullable=False),
        sa.Column('attempt_id', sa.Uuid(), nullable=False),
        sa.Column('jpeg_sha256', sa.String(64), nullable=False),
        sa.Column('identity', JSONB(), nullable=False),
        sa.ForeignKeyConstraint(['app_user_id'], ['app_users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['product_id', 'variant_id'],
                                ['nutrition_shared_catalog_variants.product_id', 'nutrition_shared_catalog_variants.id'],
                                ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('app_user_id', 'product_id'),
        sa.UniqueConstraint('app_user_id', 'scan_id', name='uq_nutrition_shared_confirmation_scan'),
        sa.UniqueConstraint('product_id', 'jpeg_sha256', name='uq_nutrition_shared_confirmation_jpeg'),
    )
    op.create_index('ix_nutrition_shared_confirmation_variant', 'nutrition_shared_catalog_confirmations', ['variant_id'])


def downgrade():
    op.drop_table('nutrition_shared_catalog_confirmations')
    op.drop_table('nutrition_shared_catalog_variants')
    op.drop_table('nutrition_shared_catalog_products')
