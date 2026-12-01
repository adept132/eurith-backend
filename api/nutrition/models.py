from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    BigInteger, Boolean, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, LargeBinary, Numeric, String,
    UniqueConstraint, Uuid, false,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.services.models import Base


class Owner:
    app_user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("app_users.id", ondelete="CASCADE"),
                                              primary_key=True, sort_order=-1)


class NutritionProfile(Owner, Base):
    __tablename__ = "nutrition_profiles"
    confirmed_birth_date_revision: Mapped[int | None] = mapped_column(Integer)
    mode: Mapped[str | None] = mapped_column(String(24))
    physical_goal_reviewed_revision: Mapped[int | None] = mapped_column(Integer)
    training_review_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    training_review_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class NutritionState(Owner, Base):
    __tablename__ = "nutrition_sync_states"
    epoch: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    committed_seq: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    reset_from_epoch: Mapped[UUID | None] = mapped_column(Uuid)
    last_reset_operation_id: Mapped[UUID | None] = mapped_column(Uuid)


class NutritionGoalRevision(Owner, Base):
    __tablename__ = "nutrition_goal_revisions"
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid)
    effective_date: Mapped[date] = mapped_column(Date)
    kcal: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    protein: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    fat: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    carb: Mapped[Decimal] = mapped_column(Numeric(9, 3))
    source: Mapped[str | None] = mapped_column(String(16))
    program: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    __table_args__ = (UniqueConstraint("app_user_id", "id"),)


class NutritionFood(Owner, Base):
    __tablename__ = "nutrition_foods"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    name: Mapped[str] = mapped_column(String(160))
    kcal: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    protein: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    fat: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    carb: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    details: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True), nullable=True)


class NutritionMeal(Owner, Base):
    __tablename__ = "nutrition_meals"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    deleted: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    diary_date: Mapped[date] = mapped_column(Date)
    timezone: Mapped[str] = mapped_column(String(64))
    category: Mapped[str] = mapped_column(String(16))


class NutritionMealLine(Base):
    __tablename__ = "nutrition_meal_lines"
    app_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    meal_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    quantity_g: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    food_id: Mapped[UUID] = mapped_column(Uuid)
    food_revision: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict] = mapped_column(JSONB)
    __table_args__ = (ForeignKeyConstraint(
        ["app_user_id", "meal_id"], ["nutrition_meals.app_user_id", "nutrition_meals.id"], ondelete="CASCADE"
    ),)


class NutritionDay(Owner, Base):
    __tablename__ = "nutrition_diary_days"
    diary_date: Mapped[date] = mapped_column(Date, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))


class NutritionSavedItem(Owner, Base):
    __tablename__ = "nutrition_saved_items"
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    payload: Mapped[dict] = mapped_column(JSONB)


class NutritionReceipt(Owner, Base):
    __tablename__ = "nutrition_receipts"
    epoch: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    operation_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSONB)


class NutritionEvent(Owner, Base):
    __tablename__ = "nutrition_events"
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    item_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    transaction_event_count: Mapped[int] = mapped_column(Integer)
    document: Mapped[dict] = mapped_column(JSONB)


class NutritionSnapshot(Owner, Base):
    __tablename__ = "nutrition_snapshots"
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    epoch: Mapped[UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(BigInteger)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    page_count: Mapped[int] = mapped_column(Integer)


class NutritionSnapshotPage(Base):
    __tablename__ = "nutrition_snapshot_pages"
    app_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    snapshot_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    page: Mapped[int] = mapped_column(Integer, primary_key=True)
    documents: Mapped[list] = mapped_column(JSONB)
    __table_args__ = (ForeignKeyConstraint(
        ["app_user_id", "snapshot_id"], ["nutrition_snapshots.app_user_id", "nutrition_snapshots.id"],
        ondelete="CASCADE",
    ),)


class NutritionScanAttempt(Owner, Base):
    __tablename__ = "nutrition_scan_attempts"
    epoch: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    scan_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    attempt_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    jpeg_sha256: Mapped[str] = mapped_column(String(64))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[int | None] = mapped_column(Integer)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    photos_managed: Mapped[bool] = mapped_column(Boolean, server_default=false(), default=False)
    __table_args__ = (Index("ix_nutrition_scan_attempts_expires_at", "expires_at"),)


class NutritionScanMedia(Owner, Base):
    __tablename__ = "nutrition_scan_media"
    epoch: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    scan_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    source_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    name: Mapped[str | None] = mapped_column(String(160))
    original: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    nutrition_fragment: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    identity_fragment: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    extra_identity_fragment: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    __table_args__ = (Index("ix_nutrition_scan_media_expiry", "expires_at"),)
