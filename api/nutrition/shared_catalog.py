from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import re
from unicodedata import normalize
from uuid import UUID, uuid4

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.models import NutritionScanAttempt, NutritionScanMedia
from api.nutrition.scan_media import save_photo_fragments
from api.nutrition.schemas import FoodData, MealLineData, decimal_text
from api.nutrition.shared_catalog_models import SharedCatalogConfirmation, SharedCatalogProduct, SharedCatalogVariant


MACRONUTRIENTS = ("protein", "fat", "carb")
PRINTED_NUMBER = re.compile(r"[0-9]{1,7}(?:\.[0-9]{1,8})?")
BARCODE_LENGTHS = {8, 12, 13, 14}
REQUIRED_CONFIRMATIONS = 5
JOULES_PER_KCAL = 4184


def identity_key(value: str) -> str:
    return " ".join(normalize("NFC", value).lower().split())


def valid_check_digit(digits: str) -> bool:
    weighted = sum(int(number) * (1 if index % 2 == 0 else 3) for index, number in enumerate(reversed(digits)))
    return weighted % 10 == 0


def valid_barcode(value: str) -> bool:
    if len(value) not in BARCODE_LENGTHS or not re.fullmatch(r"[0-9]+", value):
        return False
    if valid_check_digit(value):
        return True
    if len(value) != 8 or not value.startswith("0"):
        return False
    # UPC-E suppresses zeros from a GTIN-12. Expand only for validation and retain the exact scanned code.
    selector, check = value[-2:]
    if selector in "012":
        expanded = value[:3] + selector + "0000" + value[3:6]
    elif selector == "3" and value[3] >= "3":
        expanded = value[:4] + "00000" + value[4:6]
    elif selector == "4" and value[4] != "0":
        expanded = value[:5] + "00000" + value[5]
    elif selector in "56789" and value[5] != "0":
        expanded = value[:6] + "0000" + selector
    else:
        return False
    return valid_check_digit(expanded + check)


def canonical_shared_food(food: FoodData) -> dict:
    canonical = food.model_dump(exclude_none=True)
    canonical["nutrients"] = {key: decimal_text(Decimal(value)) if value is not None else None
                              for key, value in food.nutrients.model_dump().items()}
    canonical["basis"] = {"quantity": decimal_text(Decimal(food.base_quantity)), "unit": food.base_unit}
    canonical["source"] = "shared_catalog"
    return canonical


async def shared_food_copy(db: AsyncSession, identifier: UUID, food: FoodData) -> dict | None:
    variant = await db.get(SharedCatalogVariant, identifier)
    if variant is None or variant.published_at is None and variant.review_status != "superseded":
        return None
    requested = canonical_shared_food(food)
    if "barcode" in variant.food:
        requested.setdefault("barcode", variant.food["barcode"])
    return variant.food if requested == variant.food else None


def printed_number(value: object) -> Decimal | None:
    return Decimal(value) if isinstance(value, str) and PRINTED_NUMBER.fullmatch(value) else None


def confirmed_energy_joules(result: dict, food: FoodData, kind: str) -> Decimal | None:
    bases = [basis for basis in result.get("bases", []) if basis.get("kind") == kind]
    if len(bases) != 1:
        return None
    basis = bases[0]
    energy = basis.get("energy") or {}
    printed_energy = printed_number(energy.get("value"))
    unit = energy.get("unit")
    if printed_energy is None or unit not in ("kcal", "kJ") or basis.get("unit") != food.base_unit:
        return None
    printed_quantity = basis.get("quantity")
    if kind == "serving" and printed_quantity is None and food.base_unit == "serving":
        printed_quantity = "1"
    expected = food.nutrients.model_dump()
    if (expected["kcal"] is None or printed_number(printed_quantity) != Decimal(food.base_quantity)
            or any(expected[key] is None or printed_number(basis.get(key)) != Decimal(expected[key])
                   for key in MACRONUTRIENTS)):
        return None
    energy_joules = printed_energy * (1000 if unit == "kJ" else JOULES_PER_KCAL)
    diary_kcal = printed_energy
    if unit == "kJ":
        diary_kcal = (energy_joules / JOULES_PER_KCAL).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return energy_joules if diary_kcal == Decimal(expected["kcal"]) else None


def review_identity(food: FoodData, scan_result: dict, *, local_barcode: bool) -> dict | None:
    observed = scan_result.get("identity") or {}
    observed_sources = scan_result.get("identity_sources") or {}
    identity = {}
    for field in ("name", "brand", "barcode"):
        value, original = getattr(food, field), observed.get(field)
        key = str.strip if field == "barcode" else identity_key
        if original and (value is None or key(value) != key(original)):
            return None
        if value is not None:
            if field == "barcode" and not valid_barcode(value):
                return None
            source = observed_sources.get(field, "nutrition_photo") if original else "reviewed"
            if field == "barcode" and local_barcode:
                identity[field] = {"value": value, "source": "ml_kit", **({"observed_source": source} if original else {})}
            else:
                identity[field] = {"value": value, "source": source}
    return identity if food.barcode or (food.brand and identity_key(food.brand) and identity_key(food.name)) else None


async def catalog_product(db: AsyncSession, food: FoodData) -> SharedCatalogProduct | None:
    brand = identity_key(food.brand) if food.brand else None
    name = identity_key(food.name) if brand else None
    match = []
    if food.barcode:
        match.append(SharedCatalogProduct.barcode == food.barcode)
    if brand:
        match.append((SharedCatalogProduct.brand_key == brand) & (SharedCatalogProduct.name_key == name))
    products = (await db.scalars(select(SharedCatalogProduct).where(or_(*match)))).all()
    if len(products) > 1:
        return None
    if not products:
        product = SharedCatalogProduct(id=uuid4(), barcode=food.barcode, brand_key=brand, name_key=name)
        db.add(product)
        await db.flush()
        return product
    product = products[0]
    if food.barcode and product.barcode and food.barcode != product.barcode:
        return None
    if brand and product.brand_key and (brand, name) != (product.brand_key, product.name_key):
        return None
    return product


async def record_confirmation(db: AsyncSession, owner: int, attempt: NutritionScanAttempt, kind: str,
                              food: FoodData, identity: dict, energy_joules: Decimal):
    reused_scan = await db.scalar(select(SharedCatalogConfirmation.scan_id).where(
        SharedCatalogConfirmation.app_user_id == owner, SharedCatalogConfirmation.scan_id == attempt.scan_id,
    ))
    if reused_scan is not None:
        return
    product = await catalog_product(db, food)
    if product is None:
        return
    taken = await db.scalar(select(SharedCatalogConfirmation.scan_id).where(
        SharedCatalogConfirmation.product_id == product.id,
        or_(SharedCatalogConfirmation.app_user_id == owner, SharedCatalogConfirmation.jpeg_sha256 == attempt.jpeg_sha256),
    ).limit(1))
    if taken is not None:
        return

    if product.brand_key is None and food.brand is not None:
        product.brand_key, product.name_key = identity_key(food.brand), identity_key(food.name)
    canonical = canonical_shared_food(food)
    fingerprint = (kind, canonical["basis"], canonical["nutrients"])
    # Preserve existing variant keys where the diary energy is exact. Include the original
    # energy for rounded conversions so distinct labels with the same displayed kcal never merge.
    if energy_joules != Decimal(canonical["nutrients"]["kcal"]) * JOULES_PER_KCAL:
        fingerprint = (*fingerprint, format(energy_joules.normalize(), "f"))
    key_data = json.dumps(fingerprint, sort_keys=True)
    nutrient_key = sha256(key_data.encode()).hexdigest()
    variant = await db.scalar(select(SharedCatalogVariant).where(
        SharedCatalogVariant.product_id == product.id, SharedCatalogVariant.nutrient_key == nutrient_key,
    ))
    if variant is None:
        variant = SharedCatalogVariant(id=uuid4(), product_id=product.id, nutrient_key=nutrient_key,
                                       food=canonical, search_text=identity_key(f"{food.brand or ''} {food.name}"),
                                       basis_kind=kind, printed_energy_joules=energy_joules)
        db.add(variant)
        await db.flush()
    elif (variant.published_at is None and variant.review_status != "superseded"
          and identity_key(variant.food["name"]) == identity_key(food.name)):
        # Add only missing identity fields to the candidate.
        variant.food = {**{key: canonical[key] for key in ("barcode", "brand") if key in canonical}, **variant.food}
        variant.search_text = identity_key(f"{variant.food.get('brand', '')} {variant.food['name']}")
    if variant.basis_kind is None:
        variant.basis_kind = kind
        variant.printed_energy_joules = energy_joules

    confirmation = insert(SharedCatalogConfirmation).values(
        app_user_id=owner, product_id=product.id, variant_id=variant.id, scan_id=attempt.scan_id,
        epoch=attempt.epoch, attempt_id=attempt.attempt_id, jpeg_sha256=attempt.jpeg_sha256, identity=identity,
    ).on_conflict_do_nothing().returning(SharedCatalogConfirmation.scan_id)
    if (await db.execute(confirmation)).scalar_one_or_none() is None:
        return
    published_variant = await db.scalar(select(SharedCatalogVariant.id).where(
        SharedCatalogVariant.product_id == product.id, SharedCatalogVariant.published_at.is_not(None),
    ))
    if food.barcode and (published_variant is None or published_variant == variant.id):
        product.barcode = product.barcode or food.barcode
    if variant.published_at is not None:
        if food.barcode and "barcode" not in variant.food and identity_key(variant.food["name"]) == identity_key(food.name):
            # The variant's original nutrition and personal copies stay unchanged when an exact code is confirmed.
            variant.food = {**variant.food, "barcode": food.barcode}
        return
    votes = await db.scalar(select(func.count()).select_from(SharedCatalogConfirmation).where(
        SharedCatalogConfirmation.variant_id == variant.id,
    ))
    if votes == REQUIRED_CONFIRMATIONS and published_variant is None:
        variant.published_at = datetime.now(timezone.utc)


async def record_label_confirmations(db: AsyncSession, owner: int, epoch: UUID,
                                     lines: list[MealLineData], canonical_lines: list[dict]):
    eligible = []
    now = datetime.now(timezone.utc)
    for line, snapshot in zip(lines, canonical_lines, strict=True):
        evidence = line.label_confirmation
        if evidence is None or snapshot["food"].get("source") != "label_scan":
            continue
        attempt = await db.get(NutritionScanAttempt, (owner, epoch, evidence.scan_id, evidence.attempt_id))
        if attempt is None or attempt.status != 200 or attempt.expires_at <= now or not attempt.result:
            continue
        food = FoodData.model_validate(snapshot["food"])
        media = await db.get(NutritionScanMedia, (owner, epoch, attempt.scan_id))
        if media is None and attempt.photos_managed:
            continue
        if media is not None and (media.deleted_at is not None or media.expires_at <= now
                                  or media.source_sha256 != attempt.jpeg_sha256):
            continue
        await save_photo_fragments(db, attempt, food.name, now)
        identity = review_identity(food, attempt.result, local_barcode=evidence.barcode_source == "ml_kit")
        energy_joules = confirmed_energy_joules(attempt.result, food, evidence.basis_kind)
        if identity is not None and energy_joules is not None:
            eligible.append((attempt, evidence.basis_kind, food, identity, energy_joules))
    if eligible:
        # A meal may contain several products. One transaction lock orders identity resolution and publication
        # across users, including when a barcode is first added to an existing product found by name.
        await lock_shared_catalog(db)
        now = datetime.now(timezone.utc)
        for attempt, kind, food, identity, energy_joules in eligible:
            if attempt.expires_at > now:
                await record_confirmation(db, owner, attempt, kind, food, identity, energy_joules)


async def lock_shared_catalog(db: AsyncSession):
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('nutrition_shared_catalog', 0))"))


async def search_shared_catalog(db: AsyncSession, value: str) -> list[dict]:
    query = identity_key(value)
    if not query:
        return []
    published = select(SharedCatalogVariant).where(SharedCatalogVariant.published_at.is_not(None))
    if re.fullmatch(r"[0-9]+", query):
        if not valid_barcode(query):
            return []
        published = published.join(SharedCatalogProduct).where(
            SharedCatalogProduct.barcode == query, SharedCatalogVariant.food["barcode"].astext == query,
        )
    else:
        searchable = SharedCatalogVariant.search_text
        name = SharedCatalogVariant.food["name"].astext
        sort = case((func.lower(name) == query, 0), (searchable == query, 1),
                    (searchable.startswith(query, autoescape=True), 2), else_=3)
        published = published.where(searchable.contains(query, autoescape=True)).order_by(sort)
    variants = await db.scalars(published.order_by(SharedCatalogVariant.search_text, SharedCatalogVariant.id).limit(20))
    return [{"id": str(variant.id), "food": variant.food} for variant in variants]


async def superseded_catalog_ids(db: AsyncSession, current_ids: list[UUID]) -> list[str]:
    if not current_ids:
        return []
    variant = SharedCatalogVariant
    families = select(variant.product_id).where(variant.id.in_(current_ids))
    ids = await db.scalars(select(variant.id).where(
        variant.product_id.in_(families), variant.review_status == "superseded",
        variant.id.not_in(current_ids),
    ))
    return [str(identifier) for identifier in ids]
