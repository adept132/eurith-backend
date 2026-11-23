from uuid import UUID

from sqlalchemy import Boolean, ForeignKey, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from api.services.models import Base


class RestaurantCard(Base):
    __tablename__ = "nutrition_restaurant_cards"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    chain: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    search_name: Mapped[str] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)


class RestaurantVariant(Base):
    __tablename__ = "nutrition_restaurant_variants"

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    card_id: Mapped[UUID] = mapped_column(ForeignKey(RestaurantCard.id), index=True)
    position: Mapped[int]
    active: Mapped[bool] = mapped_column(Boolean)
    food: Mapped[dict] = mapped_column(JSONB)
    source_row: Mapped[dict] = mapped_column(JSONB)
    default_quantity: Mapped[str | None] = mapped_column(Text)
