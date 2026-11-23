"""Validate the 553-card snapshot and optionally load it into a local QA database."""

import argparse
import asyncio
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid5

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.nutrition.restaurant_catalog import menu_search_text
from api.nutrition.restaurant_models import RestaurantCard, RestaurantVariant
from api.nutrition.schemas import FoodData, decimal_text


NAMESPACE = UUID("b3f89c1e-a774-4a74-9e37-dc6f79a00af0")
FILES = {"dish-cards.jsonl": {"dish"}, "combo-and-set-cards.jsonl": {"set", "combo"}}
MENUS = {
    "Burger King": ("s3.burgerkingrus.ru", "бургер кинг bk бк"),
    "Вкусно — и точка": ("vkusnoitochka.ru", "vkusno i tochka"),
}
BASES = {"100_g": ("100.000", "g"), "100_ml": ("100.000", "ml"), "10_ml": ("10.000", "ml")}
DISPLAY_UNITS = {"g": "г", "ml": "мл", "piece": "шт."}
NUTRIENTS = {"kcal": "kcal", "protein": "protein_g", "fat": "fat_g", "carb": "carbohydrates_g"}


def amount(value: int | Decimal) -> str:
    if not isinstance(value, (int, Decimal)) or isinstance(value, bool):
        raise ValueError("expected a number from the published source")
    result = decimal_text(Decimal(value))
    if Decimal(result) != value or value < 0:
        raise ValueError("number cannot be stored without losing precision")
    return result


def prepare_variant(card: dict, card_id: UUID, row: dict, position: int) -> dict:
    origin = row["source"]
    url = urlsplit(origin["url"])
    if (row["chain"] != card["chain"] or row["market"] != card["market"]
            or row["region"] != card["region"] or url.scheme != "https"
            or url.netloc != MENUS[card["chain"]][0] or origin["type"] != "official_pdf"
            or url.fragment != f"page={origin['page']}"):
        raise ValueError("row identity or source does not match the card")
    quantity = amount(row["portion"]["amount"])
    unit = row["portion"]["unit"]
    published = {item["basis"]: item for item in row["nutrition"]}
    if (not published or len(published) != len(row["nutrition"])
            or any(item["method"] != "published" or item["option"] is not None for item in row["nutrition"])
            or published.keys() - {*BASES, "portion"}):
        raise ValueError("expected distinct published nutrition bases")
    for item in published.values():
        for column in NUTRIENTS.values():
            amount(item[column])
        if item["kj"] is not None:
            amount(item["kj"])
    if "portion" in published:
        nutrition = published["portion"]
        basis_quantity, basis_unit = ("1.000", "serving") if unit == "piece" else (quantity, unit)
        default = basis_quantity
    else:
        # A volume printed beside per-100-g values cannot be converted without density.
        key = next((key for key in published if BASES[key][1] == unit), next(iter(published)))
        nutrition = published[key]
        basis_quantity, basis_unit = BASES[key]
        default = quantity if unit == basis_unit else None
    size = row["size"]
    name = card["name"]
    if len(card["variants"]) > 1:
        label = size or f"{quantity.rstrip('0').rstrip('.')} {DISPLAY_UNITS[unit]}"
        name = f"{name} · {label}"
    food = FoodData.model_validate({
        "name": name, "brand": card["chain"], "source": "official_menu",
        "nutrients": {key: amount(nutrition[column]) for key, column in NUTRIENTS.items()},
        "basis": {"quantity": basis_quantity, "unit": basis_unit},
        "menu_source": {"kind": card["kind"], "market": card["market"], "size": size,
                        "portion": {"amount": quantity, "unit": unit},
                        **{key: origin[key] for key in ("url", "publication_date", "retrieved_on", "page")}},
    }).model_dump(mode="json", exclude_none=True)
    source_row = json.loads(json.dumps(row, default=float))
    identity = json.dumps({"food": food, "row": source_row}, ensure_ascii=False, sort_keys=True)
    return {"id": uuid5(card_id, identity), "card_id": card_id, "position": position, "active": True,
            "food": food, "source_row": source_row, "default_quantity": default}


def read_snapshot(directory: Path) -> tuple[list[dict], list[dict]]:
    cards, variants = [], []
    row_locations = set()
    for filename, expected_kinds in FILES.items():
        path = directory / filename
        for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            try:
                card = json.loads(line, parse_float=Decimal)
                if (not re.fullmatch(r"[a-f0-9]{24}", card["id"]) or card["kind"] not in expected_kinds
                        or not card["variants"] or card["market"] != "RU"):
                    raise ValueError("invalid restaurant card")
                card_id = uuid5(NAMESPACE, card["id"])
                search_name = menu_search_text(card["name"])
                search_text = menu_search_text(" ".join([
                    card["name"], card["chain"], MENUS[card["chain"]][1],
                    *(row["name"] for row in card["variants"]),
                    *(row["size"] for row in card["variants"] if row["size"]),
                ]))
                cards.append({"id": card_id, "name": card["name"], "chain": card["chain"], "kind": card["kind"],
                              "search_name": search_name, "search_text": search_text})
                for position, row in enumerate(card["variants"]):
                    location = (row["source"]["url"], row["source"]["snapshot_line"])
                    if location in row_locations:
                        raise ValueError("published source row is repeated")
                    row_locations.add(location)
                    variants.append(prepare_variant(card, card_id, row, position))
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{path}:{line_number}: {error}") from error
    counts = (sum(card["kind"] == "dish" for card in cards), sum(card["kind"] == "set" for card in cards),
              sum(card["kind"] == "combo" for card in cards), len(variants))
    if counts != (534, 19, 0, 736) or len({card["id"] for card in cards}) != len(cards):
        raise ValueError(f"unexpected snapshot counts (dishes, sets, combos, variants): {counts}")
    return cards, variants


async def load_snapshot(db, cards: list[dict], variants: list[dict]) -> None:
    # Upserting cards in a stable order serializes imports of the same cards.
    card_insert = insert(RestaurantCard).values(sorted(cards, key=lambda card: card["id"]))
    await db.execute(card_insert.on_conflict_do_update(index_elements=[RestaurantCard.id], set_={
        key: card_insert.excluded[key] for key in ("name", "chain", "kind", "search_name", "search_text")
    }))
    await db.execute(update(RestaurantVariant).where(
        RestaurantVariant.card_id.in_([card["id"] for card in cards]), RestaurantVariant.active,
        RestaurantVariant.id.not_in([variant["id"] for variant in variants]),
    ).values(active=False))
    variant_insert = insert(RestaurantVariant).values(variants)
    await db.execute(variant_insert.on_conflict_do_update(index_elements=[RestaurantVariant.id], set_={
        "position": variant_insert.excluded.position, "active": True,
    }))


async def apply(database_url: str, cards: list[dict], variants: list[dict]) -> None:
    url = make_url(database_url)
    if url.drivername != "postgresql+asyncpg" or not url.database:
        raise SystemExit("DATABASE_URL must name a PostgreSQL database using postgresql+asyncpg.")
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine).begin() as db:
            await load_snapshot(db, cards, variants)
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Path to grouped-736")
    parser.add_argument("--apply", action="store_true", help="Write to the database explicitly set in DATABASE_URL")
    args = parser.parse_args()
    cards, variants = read_snapshot(args.directory)
    if args.apply:
        if not (database := os.environ.get("DATABASE_URL")):
            parser.error("--apply requires DATABASE_URL")
        asyncio.run(apply(database, cards, variants))
    action = "Loaded" if args.apply else "Validated"
    print(f"{action} {len(cards)} cards (534 dishes, 19 sets, 0 combos), {len(variants)} variants.")


if __name__ == "__main__":
    main()
