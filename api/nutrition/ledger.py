from datetime import date, timezone
from decimal import Decimal
from hashlib import sha256
import json
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.catalog import catalog_staples
from api.nutrition.models import (
    NutritionDay, NutritionEvent, NutritionFood, NutritionMeal, NutritionMealLine, NutritionReceipt,
    NutritionSavedItem, NutritionState,
)
from api.nutrition.restaurant_catalog import restaurant_food_copy
from api.nutrition.schemas import (
    DeleteMealData, DishData, FoodData, MealData, MealLineData, OccurrenceData, Operation, RoutineData,
    calculate_amounts, decimal_text, diary_zone,
)
from api.nutrition.shared_catalog import record_label_confirmations, shared_food_copy


KINDS = ("kcal", "protein", "fat", "carb")


def document(kind: str, identifier, revision: int, payload: dict) -> dict:
    return {"entity_type": kind, "entity_id": str(identifier), "revision": revision, "payload": payload}


def day_document(day: NutritionDay) -> dict:
    return document("day", day.diary_date, day.revision, {"status": day.status})


def append_documents(db: AsyncSession, state: NutritionState, docs: list[dict]):
    state.committed_seq += 1
    db.add_all([
        NutritionEvent(app_user_id=state.app_user_id, seq=state.committed_seq, item_index=index,
                       transaction_event_count=len(docs), document=doc)
        for index, doc in enumerate(docs)
    ])


def nutrient_payload(values: dict[str, Decimal | None]) -> dict[str, str | None]:
    return {key: decimal_text(value) if value is not None else None for key, value in values.items()}


def food_payload(food: NutritionFood) -> dict:
    return {"name": food.name, "nutrients": nutrient_payload({key: getattr(food, key) for key in KINDS}),
            **(food.details or {})}


def line_payload(line_id, food_id, revision, quantity_g: Decimal | None, snapshot: dict) -> dict:
    payload = {"id": str(line_id), "food_id": str(food_id), "food_revision": revision, **snapshot}
    if quantity_g is not None:
        payload["quantity_g"] = decimal_text(quantity_g)
    return payload


def meal_payload(meal: NutritionMeal, lines: list[NutritionMealLine]) -> dict:
    if meal.deleted:
        return {"deleted": True}
    return {
        "occurred_at": meal.occurred_at.astimezone(timezone.utc).isoformat(),
        "diary_date": meal.diary_date.isoformat(),
        "timezone": meal.timezone,
        "category": meal.category,
        "lines": [line_payload(line.id, line.food_id, line.food_revision, line.quantity_g, line.snapshot)
                  for line in lines],
    }


def meal_document(meal: NutritionMeal, lines: list[NutritionMealLine]) -> dict:
    return document("meal", meal.id, meal.revision, meal_payload(meal, lines))


def saved_item_document(item: NutritionSavedItem) -> dict:
    return document(item.kind, item.id, item.revision, item.payload)


def encoded(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def store_food(db: AsyncSession, owner: int, identifier: UUID, data: FoodData) -> NutritionFood:
    details = data.model_dump(mode="json", include={"source", "basis", "brand", "barcode", "menu_source", "recipe_id"},
                              exclude_none=True)
    if data.basis is not None:
        details["basis"]["quantity"] = decimal_text(Decimal(data.basis.quantity))
    food = NutritionFood(app_user_id=owner, id=identifier, name=data.name, revision=1, details=details or None, **{
        key: Decimal(value) if value is not None else None for key, value in data.nutrients.model_dump().items()
    })
    db.add(food)
    return food


async def create_food(db, owner, operation, data: FoodData):
    if data.source == "recipe":
        return "validation_error"
    existing = await db.get(NutritionFood, {"app_user_id": owner, "id": operation.entity_id})
    if data.source in ("shared_catalog", "official_menu"):
        copy_catalog_food = restaurant_food_copy if data.source == "official_menu" else shared_food_copy
        copy = await copy_catalog_food(db, operation.entity_id, data)
        if copy is None:
            return "validation_error"
        if existing is not None:
            payload = food_payload(existing)
            if (payload.get("source") != data.source
                    or await copy_catalog_food(db, existing.id, FoodData.model_validate(payload)) is None):
                return "revision_conflict"
            return [document("food", existing.id, existing.revision, payload)]
        data = FoodData.model_validate(copy)
    elif existing is not None:
        return "revision_conflict"
    food = store_food(db, owner, operation.entity_id, data)
    return [document("food", food.id, 1, food_payload(food))]


async def line_snapshots(db, owner: int, lines: list[MealLineData]) -> list[dict] | str:
    if len({line.id for line in lines}) != len(lines):
        return "validation_error"
    food_ids = {line.food_id for line in lines if line.catalog_fdc_id is None}
    foods = {}
    if food_ids:
        existing = await db.scalars(select(NutritionFood).where(
            NutritionFood.app_user_id == owner, NutritionFood.id.in_(food_ids)
        ))
        foods = {food.id: food for food in existing}
        if foods.keys() != food_ids:
            return "dependency_missing"
    snapshots = []
    for line in lines:
        values = {key: Decimal(value) if value is not None else None
                  for key, value in line.food.nutrients.model_dump().items()}
        if line.catalog_fdc_id is None:
            food = foods[line.food_id]
            if (food.revision != line.food_revision or line.food.name != food.name
                    or any(value != getattr(food, key) for key, value in values.items())):
                return "validation_error"
            canonical_food = food_payload(food)
            snapshot = {"food": canonical_food, "source": canonical_food.get("source", "manual")}
        else:
            staple = catalog_staples().get(line.catalog_fdc_id)
            if (staple is None or line.food_id != staple.food_id or line.food.name not in staple.names
                    or values != staple.nutrients):
                return "validation_error"
            snapshot = {"food": {"name": line.food.name, "nutrients": nutrient_payload(staple.nutrients)},
                        "source": "catalog", "catalog_fdc_id": line.catalog_fdc_id}
        canonical_food = snapshot["food"]
        recipe_id = str(line.food.recipe_id) if line.food.recipe_id is not None else None
        basis = canonical_food.get("basis", {"quantity": "100", "unit": "g"})
        if (line.food.base_unit != basis["unit"] or Decimal(line.food.base_quantity) != Decimal(basis["quantity"])
                or (line.food.source is not None and line.food.source != canonical_food.get("source"))
                or (line.food.brand is not None and line.food.brand != canonical_food.get("brand"))
                or recipe_id != canonical_food.get("recipe_id")):
            return "validation_error"
        if line.food.menu_source is not None and (line.food.menu_source.model_dump(mode="json", exclude_none=True)
                                                  != snapshot["food"].get("menu_source")):
            return "validation_error"
        if (line.food.barcode is not None and line.food.barcode != snapshot["food"].get("barcode")
                and (snapshot["food"].get("source") != "shared_catalog"
                     or await shared_food_copy(db, line.food_id, line.food) is None)):
            return "validation_error"
        snapshot.update({
            "base_quantity": basis["quantity"], "base_unit": basis["unit"],
            "actual": calculate_amounts(line.food.nutrients, line.amount, basis["quantity"]),
            "unknown_reason": "not_provided" if None in values.values() else None,
        })
        if line.quantity is not None:
            snapshot["quantity"] = decimal_text(Decimal(line.quantity))
        snapshots.append(snapshot)
    return snapshots


def matches_dish(lines: list[MealLineData], snapshots: list[dict], items: list[dict], factor: Decimal) -> bool:
    if len(lines) != len(items):
        return False
    for line, snapshot, item in zip(lines, snapshots, items, strict=True):
        item_quantity = item["quantity_g"] if "quantity_g" in item else item["quantity"]
        scaled_quantity = decimal_text(Decimal(item_quantity) * factor)
        if (str(line.food_id) != item["food_id"] or line.food_revision != item["food_revision"]
                or line.catalog_fdc_id != item.get("catalog_fdc_id") or snapshot["food"] != item["food"]
                or snapshot["base_unit"] != item["base_unit"] or Decimal(line.amount) != Decimal(scaled_quantity)):
            return False
    return True


def meal_lines(meal: NutritionMeal, lines: list[MealLineData], snapshots: list[dict]) -> list[NutritionMealLine]:
    return [NutritionMealLine(
        app_user_id=meal.app_user_id, meal_id=meal.id, position=index, id=line.id, food_id=line.food_id,
        food_revision=line.food_revision, quantity_g=Decimal(line.quantity_g) if line.quantity_g is not None else None,
        snapshot=snapshot,
    ) for index, (line, snapshot) in enumerate(zip(lines, snapshots, strict=True))]


async def mark_day_partial(db: AsyncSession, owner: int, day_date: date) -> dict:
    day = await db.get(NutritionDay, {"app_user_id": owner, "diary_date": day_date})
    if day is None:
        day = NutritionDay(app_user_id=owner, diary_date=day_date, status="partial", revision=1)
        db.add(day)
    else:
        day.status = "partial"
        day.revision += 1
    return day_document(day)


async def create_meal(db, owner, operation, data: MealData, *, dish_items=None, factor=Decimal(1)):
    if await db.get(NutritionMeal, {"app_user_id": owner, "id": operation.entity_id}) is not None:
        return "revision_conflict"
    snapshots = await line_snapshots(db, owner, data.lines)
    if isinstance(snapshots, str):
        return snapshots
    if dish_items is not None and not matches_dish(data.lines, snapshots, dish_items, factor):
        return "validation_error"
    meal = NutritionMeal(app_user_id=owner, id=operation.entity_id, revision=1,
                         occurred_at=data.occurred_at, diary_date=data.diary_date,
                         timezone=data.timezone, category=data.category)
    lines = meal_lines(meal, data.lines, snapshots)
    day = await mark_day_partial(db, owner, meal.diary_date)
    db.add(meal)
    await db.flush()
    db.add_all(lines)
    return [meal_document(meal, lines), day]


async def saved_item(db, owner: int, kind: str, identifier: UUID) -> NutritionSavedItem | None:
    return await db.get(NutritionSavedItem, {"app_user_id": owner, "kind": kind, "id": identifier})


def record_saved_item(db, owner: int, operation: Operation, payload: dict) -> dict:
    item = NutritionSavedItem(app_user_id=owner, kind=operation.entity_type, id=operation.entity_id, revision=1,
                              payload=payload)
    db.add(item)
    return saved_item_document(item)


async def save_dish(db, owner: int, operation: Operation, data: DishData):
    item = await saved_item(db, owner, "dish", operation.entity_id)
    if operation.command == "create":
        if item is not None:
            return "revision_conflict"
    else:
        if item is None or item.revision != operation.base_revision:
            return "revision_conflict"
        if item.payload.get("recipe") is None or data.recipe is None:
            return "validation_error"
    snapshots = await line_snapshots(db, owner, data.items)
    if isinstance(snapshots, str):
        return snapshots
    if any(snapshot["source"] == "recipe" for snapshot in snapshots):
        return "validation_error"
    payload = {"name": data.name, "items": [
        line_payload(line.id, line.food_id, line.food_revision,
                     Decimal(line.quantity_g) if line.quantity_g is not None else None, snapshot)
        for line, snapshot in zip(data.items, snapshots, strict=True)
    ]}
    docs = []
    if data.recipe is not None:
        recipe = data.recipe
        if await db.get(NutritionFood, {"app_user_id": owner, "id": recipe.food_id}) is not None:
            return "revision_conflict"
        totals = {}
        for nutrient in KINDS:
            values = [snapshot["actual"][nutrient] for snapshot in snapshots]
            totals[nutrient] = None if None in values else decimal_text(sum(Decimal(value) for value in values))
        # FoodData enforces Amount's precision and range before anything is written.
        derived = FoodData(name=data.name, nutrients=totals, basis={"quantity": recipe.yield_g, "unit": "g"},
                           source="recipe", recipe_id=operation.entity_id)
        food = store_food(db, owner, recipe.food_id, derived)
        canonical_food = food_payload(food)
        payload["recipe"] = {"yield_g": canonical_food["basis"]["quantity"],
                             "serving_g": decimal_text(Decimal(recipe.serving_g)),
                             "food_id": str(food.id), "food": canonical_food}
        docs.append(document("food", food.id, food.revision, canonical_food))
    if item is None:
        docs.append(record_saved_item(db, owner, operation, payload))
    else:
        item.revision += 1
        item.payload = payload
        docs.append(saved_item_document(item))
    return docs


async def create_routine(db, owner: int, operation: Operation, data: RoutineData):
    if await saved_item(db, owner, "routine", operation.entity_id) is not None:
        return "revision_conflict"
    dish_ids = {variant.dish_id for variant in data.variants}
    existing = await db.scalars(select(NutritionSavedItem.id).where(
        NutritionSavedItem.app_user_id == owner, NutritionSavedItem.kind == "dish", NutritionSavedItem.id.in_(dish_ids)
    ))
    if set(existing) != dish_ids:
        return "dependency_missing"
    return [record_saved_item(db, owner, operation, data.model_dump(mode="json"))]


async def create_occurrence(db, owner: int, operation: Operation, data: OccurrenceData):
    date_number = data.diary_date.year * 10000 + data.diary_date.month * 100 + data.diary_date.day
    if operation.entity_id != UUID(data.routine_id.hex[:-8] + f"{date_number:08x}"):
        return "validation_error"
    if await saved_item(db, owner, "occurrence", operation.entity_id) is not None:
        return "occurrence_conflict"
    routine = await saved_item(db, owner, "routine", data.routine_id)
    if routine is None:
        return "dependency_missing"
    schedule = routine.payload
    if (data.diary_date.isoweekday() not in schedule["days"]
            or data.occurred_at.astimezone(diary_zone(schedule["timezone"])).date() != data.diary_date):
        return "validation_error"
    docs = []
    payload = {"status": "skipped", "routine_id": str(data.routine_id), "diary_date": data.diary_date.isoformat(),
               "variant_id": None, "portion_factor": None, "meal_id": None}
    if data.meal is not None:
        if (data.meal.occurred_at != data.occurred_at or data.meal.diary_date != data.diary_date
                or data.meal.timezone != schedule["timezone"] or data.meal.category != schedule["category"]):
            return "validation_error"
        variant = next((variant for variant in schedule["variants"] if variant["id"] == str(data.variant_id)), None)
        if variant is None:
            return "validation_error"
        dish = await saved_item(db, owner, "dish", UUID(variant["dish_id"]))
        if dish is None:
            return "dependency_missing"
        if data.recipe_portion_g is not None:
            if dish.payload.get("recipe") is None or len(data.meal.lines) != 1:
                return "validation_error"
            line = data.meal.lines[0]
            portion = Decimal(data.recipe_portion_g)
            if line.food.recipe_id != dish.id or line.quantity_g is None or Decimal(line.quantity_g) != portion:
                return "validation_error"
            docs = await create_meal(db, owner, operation, data.meal)
            payload["recipe_portion_g"] = decimal_text(portion)
        else:
            if dish.payload.get("recipe") is not None:
                return "validation_error"
            assert data.portion_factor is not None
            factor = Decimal(data.portion_factor)
            docs = await create_meal(db, owner, operation, data.meal, dish_items=dish.payload["items"], factor=factor)
            payload["portion_factor"] = decimal_text(factor)
        if isinstance(docs, str):
            return docs
        payload.update(status="confirmed", variant_id=str(data.variant_id), meal_id=str(operation.entity_id))
    docs.append(record_saved_item(db, owner, operation, payload))
    return docs


async def editable_meal(db: AsyncSession, owner: int, operation: Operation) -> NutritionMeal | None:
    meal = await db.get(NutritionMeal, {"app_user_id": owner, "id": operation.entity_id})
    if meal is None or meal.deleted or meal.revision != operation.base_revision:
        return None
    return meal


async def confirmed_occurrence(db: AsyncSession, meal: NutritionMeal) -> NutritionSavedItem | None:
    occurrence = await saved_item(db, meal.app_user_id, "occurrence", meal.id)
    if (occurrence is not None and occurrence.payload["status"] == "confirmed"
            and occurrence.payload["meal_id"] == str(meal.id)):
        return occurrence
    return None


async def clear_meal_lines(db: AsyncSession, meal: NutritionMeal):
    await db.execute(delete(NutritionMealLine).where(
        NutritionMealLine.app_user_id == meal.app_user_id, NutritionMealLine.meal_id == meal.id,
    ))


async def replace_meal(db: AsyncSession, owner: int, operation: Operation, data: MealData):
    meal = await editable_meal(db, owner, operation)
    if meal is None:
        return "revision_conflict"
    if await confirmed_occurrence(db, meal) is not None:
        return "validation_error"
    snapshots = await line_snapshots(db, owner, data.lines)
    if isinstance(snapshots, str):
        return snapshots

    affected_days = {meal.diary_date, data.diary_date}
    await clear_meal_lines(db, meal)
    meal.occurred_at = data.occurred_at
    meal.diary_date = data.diary_date
    meal.timezone = data.timezone
    meal.category = data.category
    meal.revision += 1
    lines = meal_lines(meal, data.lines, snapshots)
    db.add_all(lines)
    days = [await mark_day_partial(db, owner, day) for day in sorted(affected_days)]
    return [meal_document(meal, lines), *days]


async def delete_meal(db: AsyncSession, owner: int, operation: Operation, _data: DeleteMealData):
    meal = await editable_meal(db, owner, operation)
    if meal is None:
        return "revision_conflict"
    occurrence = await confirmed_occurrence(db, meal)
    await clear_meal_lines(db, meal)
    meal.deleted = True
    meal.revision += 1
    docs = [meal_document(meal, []), await mark_day_partial(db, owner, meal.diary_date)]
    if occurrence is not None:
        payload = {**occurrence.payload, "status": "skipped", "variant_id": None, "portion_factor": None, "meal_id": None}
        payload.pop("recipe_portion_g", None)
        occurrence.payload = payload
        occurrence.revision += 1
        docs.append(saved_item_document(occurrence))
    return docs


CREATE_HANDLERS = {
    "food": (FoodData, create_food),
    "meal": (MealData, create_meal),
    "dish": (DishData, save_dish),
    "routine": (RoutineData, create_routine),
    "occurrence": (OccurrenceData, create_occurrence),
}
CHANGE_HANDLERS = {
    ("dish", "replace"): (DishData, save_dish),
    ("meal", "replace"): (MealData, replace_meal),
    ("meal", "delete"): (DeleteMealData, delete_meal),
}


async def apply_operation(db: AsyncSession, owner: int, state, operation: Operation) -> dict:
    request = encoded(operation.model_dump(mode="json"))
    request_hash = sha256(request).hexdigest()
    key = {"app_user_id": owner, "epoch": state.epoch, "operation_id": operation.operation_id}
    existing = await db.get(NutritionReceipt, key)
    receipt = {"operation_id": str(operation.operation_id), "status": "validation_error"}
    if existing is not None:
        return ({**existing.result, "status": "already_applied"} if existing.request_hash == request_hash
                else {**receipt, "status": "operation_id_reused"})
    if len(encoded(operation.payload)) > 128 * 1024:
        return receipt
    try:
        schema, handler = (CREATE_HANDLERS[operation.entity_type] if operation.command == "create"
                           else CHANGE_HANDLERS[(operation.entity_type, operation.command)])
        data = schema.model_validate(operation.payload)
        docs = await handler(db, owner, operation, data)
    except ValidationError:
        return receipt
    if isinstance(docs, str):
        return {**receipt, "status": docs}
    if isinstance(data, MealData):
        await record_label_confirmations(db, owner, state.epoch, data.lines, docs[0]["payload"]["lines"])
    append_documents(db, state, docs)
    result_revision = next(doc["revision"] for doc in docs if doc["entity_type"] == operation.entity_type)
    result = {**receipt, "status": "applied", "result_seq": state.committed_seq, "result_revision": result_revision,
              "entity_id": str(operation.entity_id)}
    db.add(NutritionReceipt(app_user_id=owner, epoch=state.epoch, operation_id=operation.operation_id,
                            request_hash=request_hash, result=result))
    return result
