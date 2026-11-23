import re
from unicodedata import normalize
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.restaurant_models import RestaurantCard, RestaurantVariant
from api.nutrition.schemas import FoodData


def menu_search_text(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", normalize("NFKC", value).casefold().replace("ё", "е")))


async def search_restaurants(db: AsyncSession, query: str) -> list[dict]:
    query = menu_search_text(query)
    if len(query) < 2 or query.replace(" ", "").isdigit():
        return []
    cards = (await db.scalars(select(RestaurantCard).where(
        *(RestaurantCard.search_text.contains(word) for word in query.split()),
    ).order_by(
        case((RestaurantCard.search_name == query, 0),
             (RestaurantCard.search_name.startswith(query), 1), else_=2),
        RestaurantCard.name, RestaurantCard.id,
    ).limit(30))).all()
    if not cards:
        return []
    variants = await db.scalars(select(RestaurantVariant).where(
        RestaurantVariant.active, RestaurantVariant.card_id.in_([card.id for card in cards]),
    ).order_by(RestaurantVariant.position, RestaurantVariant.id))
    groups = {card.id: {"id": card.id, "name": card.name, "chain": card.chain,
                        "kind": card.kind, "variants": []} for card in cards}
    for variant in variants:
        groups[variant.card_id]["variants"].append({
            "id": variant.id, "food": variant.food, "default_quantity": variant.default_quantity,
        })
    return [card for card in groups.values() if card["variants"]]


async def restaurant_food_copy(db: AsyncSession, identifier: UUID, food: FoodData) -> dict | None:
    variant = await db.get(RestaurantVariant, identifier)
    if variant is not None and food.model_dump(mode="json", exclude_none=True) == variant.food:
        return variant.food
    return None
