from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    DateTime, ForeignKey, ForeignKeyConstraint, Index, Numeric, String, Text, UniqueConstraint, Uuid, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.nutrition.models import Owner
from api.services.models import Base


class SharedCatalogProduct(Base):
    __tablename__ = "nutrition_shared_catalog_products"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    barcode: Mapped[str | None] = mapped_column(String(14), unique=True)
    brand_key: Mapped[str | None] = mapped_column(Text)
    name_key: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (UniqueConstraint("brand_key", "name_key", name="uq_nutrition_shared_product_name"),)


class SharedCatalogVariant(Base):
    __tablename__ = "nutrition_shared_catalog_variants"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    product_id: Mapped[UUID] = mapped_column(ForeignKey("nutrition_shared_catalog_products.id", ondelete="CASCADE"))
    nutrient_key: Mapped[str] = mapped_column(String(64))
    food: Mapped[dict] = mapped_column(JSONB)
    search_text: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    basis_kind: Mapped[str | None] = mapped_column(String(12))
    printed_energy_joules: Mapped[Decimal | None] = mapped_column(Numeric(24, 10))
    review_status: Mapped[str | None] = mapped_column(String(32))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewed_by: Mapped[str | None] = mapped_column(String(128))
    __table_args__ = (
        UniqueConstraint("product_id", "nutrient_key", name="uq_nutrition_shared_variant_nutrients"),
        UniqueConstraint("product_id", "id", name="uq_nutrition_shared_variant_product"),
        Index("uq_nutrition_shared_product_published", "product_id", unique=True,
              postgresql_where=text("published_at IS NOT NULL")),
    )


class SharedCatalogConfirmation(Owner, Base):
    __tablename__ = "nutrition_shared_catalog_confirmations"
    product_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    variant_id: Mapped[UUID] = mapped_column(Uuid)
    scan_id: Mapped[UUID] = mapped_column(Uuid)
    epoch: Mapped[UUID | None] = mapped_column(Uuid)
    attempt_id: Mapped[UUID] = mapped_column(Uuid)
    jpeg_sha256: Mapped[str] = mapped_column(String(64))
    identity: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (
        ForeignKeyConstraint(["product_id", "variant_id"],
                             ["nutrition_shared_catalog_variants.product_id", "nutrition_shared_catalog_variants.id"],
                             ondelete="CASCADE"),
        UniqueConstraint("app_user_id", "scan_id", name="uq_nutrition_shared_confirmation_scan"),
        UniqueConstraint("product_id", "jpeg_sha256", name="uq_nutrition_shared_confirmation_jpeg"),
        Index("ix_nutrition_shared_confirmation_variant", "variant_id"),
    )


class SharedCatalogReport(Owner, Base):
    __tablename__ = "nutrition_shared_catalog_reports"
    variant_id: Mapped[UUID] = mapped_column(ForeignKey("nutrition_shared_catalog_variants.id", ondelete="CASCADE"),
                                            primary_key=True)
    reason: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=text("now()"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_nutrition_catalog_reports_variant", "variant_id"),)
