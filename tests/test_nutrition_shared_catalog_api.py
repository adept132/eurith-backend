import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import os
from urllib.parse import urlparse
from uuid import UUID, uuid4

import firebase_admin
from fastapi import HTTPException, Request
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import func, select, update


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1") or not urlparse(db_url).path.endswith("_test")
        or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Nutrition catalog tests require a matching localhost *_test PostgreSQL database")

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.main import app
from api.nutrition.models import NutritionScanAttempt, NutritionScanMedia
from api.nutrition.restaurant_models import RestaurantVariant
from api.nutrition.scan_media import photo_fragments, purge_expired_photos
from api.nutrition.scanner import ScanResponse, photo_regions
from api.nutrition.shared_catalog import valid_barcode
from api.nutrition.shared_catalog_models import SharedCatalogConfirmation, SharedCatalogProduct, SharedCatalogVariant
from api.routers import nutrition_scanner
from app.database import SessionLocal, engine
from scripts.import_nutrition_restaurants import load_snapshot, menu_search_text, prepare_variant


PREFIX = "/nutrition/v1"
NUTRIENTS = {"kcal": "360", "protein": "8", "fat": "3.1", "carb": "70"}


@pytest.mark.parametrize("barcode, expected", [
    ("96385074", True), ("01234505", True), ("01234531", True), ("01234543", True),
    ("01234558", True), ("01234506", False),
])
def test_ean8_and_compressed_upce_check_digits(barcode, expected):
    assert valid_barcode(barcode) is expected


@pytest.fixture
async def client(monkeypatch):
    monkeypatch.setenv("NUTRITION_SCAN_OPENROUTER_API_KEY", "fixture-key")
    monkeypatch.setenv("NUTRITION_CURSOR_SECRET", "test-only-cursor-secret-that-is-long-enough")

    async def claim(request: Request):
        if not (uid := request.headers.get("x-test-uid")):
            raise HTTPException(401)
        return {"uid": uid, "email": f"{uid}@example.test", "email_verified": True}

    app.dependency_overrides[get_current_firebase_claims] = claim
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as session:
            yield session
    finally:
        app.dependency_overrides.pop(get_current_firebase_claims)
        await engine.dispose()


async def enroll(client):
    headers = {"x-test-uid": uuid4().hex}
    assert (await client.put(PREFIX + "/onboarding/birth-date", headers=headers, json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2000-02-29",
    })).status_code == 200
    response = await client.put(PREFIX + "/onboarding/diary-only", headers=headers)
    assert response.status_code == 200
    return headers, response.json()["epoch"]


def photo(index):
    output = BytesIO()
    Image.new("RGB", (24, 24), ((index * 47) % 256, (index * 61) % 256, (index * 109) % 256)).save(output, "JPEG")
    return output.getvalue()


def sample_barcode():
    digits = f"0{uuid4().int % 10**11:011d}"
    weighted = sum(int(number) * (3 if index % 2 == 0 else 1) for index, number in enumerate(reversed(digits)))
    return digits + str(-weighted % 10)


async def scan(client, account, index, *, scan_id=None):
    scan_id = scan_id or str(uuid4())
    attempt_id = str(uuid4())
    response = await client.post(f"{PREFIX}/label-scans/{scan_id}/attempts/{attempt_id}",
                                 headers={**account[0], "Content-Type": "image/jpeg", "X-Nutrition-Scan-Policy": "1"},
                                 content=photo(index))
    assert response.status_code == 200, response.text
    return {"scan_id": scan_id, "attempt_id": attempt_id, "basis_kind": "100g"}


def label(nutrients=NUTRIENTS, *, identity=None):
    return ScanResponse(200, {"bases": [{
        "kind": "100g", "quantity": "100", "unit": "g", "energy": {"value": nutrients["kcal"], "unit": "kcal"},
        "protein": nutrients["protein"], "fat": nutrients["fat"], "carb": nutrients["carb"],
    }], **({"identity": identity} if identity else {})})


def operation(kind, payload, identifier=None):
    return {"operation_id": str(uuid4()), "entity_id": identifier or str(uuid4()), "entity_type": kind,
            "command": "create", "schema_version": 1, "base_revision": 0, "payload": payload}


def operations(food, evidence=None, *, identifier=None, quantity="125"):
    food_operation = operation("food", food, identifier)
    unit = "quantity_g" if food.get("basis", {}).get("unit", "g") == "g" else "quantity"
    meal_operation = operation("meal", {
        "occurred_at": "2026-11-22T20:00:00Z", "diary_date": "2026-11-22",
        "timezone": "Europe/Moscow", "category": "dinner", "lines": [{
            "id": str(uuid4()), "food_id": food_operation["entity_id"], unit: quantity, "food": food,
            **({"label_confirmation": evidence} if evidence else {}),
        }],
    })
    return food_operation, meal_operation


async def push(client, account, *items, expected="applied"):
    headers, epoch = account
    response = await client.post(PREFIX + "/sync/push", headers=headers, json={
        "protocol_version": 1, "epoch": epoch, "operations": list(items),
    })
    assert response.status_code == 200, response.text
    assert [receipt["status"] for receipt in response.json()["receipts"]] == [expected] * len(items)


async def search(client, account, query):
    response = await client.get(PREFIX + "/catalog/search", headers=account[0], params={"q": query})
    assert response.status_code == 200, response.text
    return response.json()["items"]


@pytest.mark.asyncio
async def test_scan_photo_deletion_preserves_the_confirmed_diary_and_publication(client, monkeypatch):
    accounts = [await enroll(client) for _ in range(6)]
    identity = {"name": f"Trail cereal {uuid4().hex}", "brand": "QA Pantry"}
    result = label(identity=identity)

    async def provider(_jpeg, _key):
        return ScanResponse(result.status, result.body, regions=(("nutrition", (100, 80, 850, 920)),))

    monkeypatch.setattr(nutrition_scanner, "call_provider", provider)
    food = {**identity, "source": "label_scan", "basis": {"quantity": "100", "unit": "g"},
            "nutrients": NUTRIENTS}
    first_scan = await scan(client, accounts[0], 30)
    path = PREFIX + "/label-scan-photos"
    headers, epoch = accounts[0]
    listing = await client.get(path, headers=headers)
    assert listing.status_code == 200
    item, = listing.json()["items"]
    assert item["scan_id"] == first_scan["scan_id"] and not item["saved"]
    assert datetime.fromisoformat(item["expires_at"]) - datetime.fromisoformat(item["created_at"]) == timedelta(hours=24)
    first_ops = operations(food, first_scan, quantity="75")
    await push(client, accounts[0], *first_ops)
    saved, = (await client.get(path, headers=headers)).json()["items"]
    assert saved["saved"] and saved["name"] == food["name"]
    model = NutritionScanMedia
    expiry = datetime.fromisoformat(saved["expires_at"])
    async with SessionLocal() as db:
        raw, fragment, saved_at = (await db.execute(select(model.original, model.nutrition_fragment, model.saved_at)
                                                  .where(model.scan_id == UUID(first_scan["scan_id"])))).one()
        assert raw is None and expiry - saved_at == timedelta(days=30)
        with Image.open(BytesIO(fragment)) as image:
            assert image.width < 24 and image.height < 24 and not image.getexif()
    before = (await client.get(PREFIX + "/sync/pull", headers=headers)).json()
    deletion = path + "/" + first_scan["scan_id"]
    foreign, foreign_epoch = accounts[5]
    assert (await client.delete(deletion, headers={**foreign, "X-Nutrition-Epoch": foreign_epoch})).status_code == 204
    assert (await client.get(path, headers=headers)).json()["items"] == [saved]

    for _ in range(2):
        assert (await client.delete(deletion, headers={**headers, "X-Nutrition-Epoch": epoch})).status_code == 204
    assert (await client.get(path, headers=headers)).json()["items"] == []
    async with SessionLocal() as db:
        assert (await db.execute(select(model.original, model.nutrition_fragment, model.identity_fragment,
                                        model.extra_identity_fragment).where(
            model.scan_id == UUID(first_scan["scan_id"])))).one() == (None, None, None, None)
    assert (await client.get(PREFIX + "/sync/pull", headers=headers)).json() == before
    for index, account in enumerate(accounts[1:5], 31):
        assert await search(client, accounts[5], food["name"]) == []
        await push(client, account, *operations(food, await scan(client, account, index)))
    published, = await search(client, accounts[5], food["name"])
    assert published["food"]["nutrients"] == {key: str(Decimal(value).quantize(Decimal('.001')))
                                              for key, value in NUTRIENTS.items()}


@pytest.mark.asyncio
async def test_photo_expiry_cleanup_leaves_no_abandoned_image(client, monkeypatch):
    account = await enroll(client)

    async def provider(_jpeg, _key):
        return label()

    monkeypatch.setattr(nutrition_scanner, "call_provider", provider)
    abandoned = await scan(client, account, 47)
    path = PREFIX + "/label-scan-photos"
    item, = (await client.get(path, headers=account[0])).json()["items"]
    deadline = datetime.fromisoformat(item["expires_at"])
    query = select(NutritionScanMedia.original).where(NutritionScanMedia.scan_id == UUID(abandoned["scan_id"]))
    async with SessionLocal() as db:
        assert await db.scalar(query)
        await purge_expired_photos(db, deadline - timedelta(microseconds=1))
        assert await db.scalar(query)
        await purge_expired_photos(db, deadline)
        assert (await db.execute(query)).first() is None
        await db.rollback()


@pytest.mark.asyncio
async def test_client_without_the_new_photo_disclosure_still_scans_without_retention(client, monkeypatch):
    account = await enroll(client)

    async def provider(_jpeg, _key):
        return label()

    monkeypatch.setattr(nutrition_scanner, "call_provider", provider)
    response = await client.post(f"{PREFIX}/label-scans/{uuid4()}/attempts/{uuid4()}",
                                 headers={**account[0], "Content-Type": "image/jpeg"}, content=photo(58))
    assert response.status_code == 200 and response.json()["bases"]
    assert (await client.get(PREFIX + "/label-scan-photos", headers=account[0])).json()["items"] == []


def test_only_valid_tight_model_regions_become_fragments():
    assert photo_regions({"regions": {"identity": [True, 0, 400, 900],
                                      "nutrition": [0, 0, 1001, 1000]}}) == ()
    assert photo_fragments(photo(48), (("nutrition", (0, 0, 1000, 1000)),)) == {}
    paired = photo_fragments(photo(48), (("nutrition", (0, 0, 650, 1000)), ("identity", (650, 0, 1000, 1000))))
    assert set(paired) == {"nutrition_fragment"}


@pytest.mark.asyncio
async def test_photo_removed_between_upload_and_recognition_is_not_restored(client, monkeypatch):
    account = await enroll(client)
    started, proceed = asyncio.Event(), asyncio.Event()
    identity = {"brand": "QA Pantry", "name": f"Deleted cereal {uuid4().hex}"}

    async def provider(_jpeg, _key):
        started.set()
        await proceed.wait()
        original = label(identity=identity)
        return ScanResponse(200, original.body, regions=(("nutrition", (100, 100, 900, 900)),))

    monkeypatch.setattr(nutrition_scanner, "call_provider", provider)
    scan_id = str(uuid4())
    running = asyncio.create_task(scan(client, account, 49, scan_id=scan_id))
    headers, epoch = account
    try:
        await asyncio.wait_for(started.wait(), 5)
        response = await client.delete(PREFIX + f"/label-scan-photos/{scan_id}",
                                       headers={**headers, "X-Nutrition-Epoch": epoch})
        assert response.status_code == 204
    finally:
        proceed.set()
        evidence = await asyncio.wait_for(running, 5)
    await push(client, account, *operations({**identity, "source": "label_scan", "nutrients": NUTRIENTS}, evidence))
    assert (await client.get(PREFIX + "/label-scan-photos", headers=headers)).json()["items"] == []
    async with SessionLocal() as db:
        image = await db.scalar(select(NutritionScanMedia.nutrition_fragment).where(
            NutritionScanMedia.scan_id == UUID(scan_id),
        ))
        assert image is None
        assert await db.scalar(select(SharedCatalogConfirmation).where(
            SharedCatalogConfirmation.scan_id == UUID(scan_id),
        )) is None
        now = datetime.now(timezone.utc)
        await db.execute(update(NutritionScanMedia).where(NutritionScanMedia.scan_id == UUID(scan_id))
                         .values(expires_at=now))
        await purge_expired_photos(db, now)
        await db.commit()
    await push(client, account, *operations({**identity, "source": "label_scan", "nutrients": NUTRIENTS}, evidence))
    async with SessionLocal() as db:
        assert await db.scalar(select(SharedCatalogConfirmation).where(
            SharedCatalogConfirmation.scan_id == UUID(scan_id),
        )) is None


@pytest.mark.asyncio
async def test_restaurant_portions_are_grouped_and_saved_with_published_values_and_origin(client):
    marker = uuid4().hex
    chain = "Burger King"
    dish = {"id": uuid4(), "name": f"Nuggets {marker}", "chain": chain, "kind": "dish"}
    kit = {"id": uuid4(), "name": f"Nuggets set {marker}", "chain": chain, "kind": "set"}
    for card in (dish, kit):
        card["search_name"] = menu_search_text(card["name"])
        card["search_text"] = menu_search_text(f"{card['name']} {chain}")

    def make_row(size, weight, kcal, page):
        return {
            "chain": chain, "name": f"Nuggets {size}", "size": size, "region": None, "market": "RU",
            "portion": {"amount": weight, "unit": "g"},
            "nutrition": [
                {"basis": basis, "kcal": energy, "kj": None, "protein_g": 13, "fat_g": 14, "carbohydrates_g": 16,
                 "method": "published", "option": None}
                for basis, energy in (("portion", kcal), ("100_g", 290))
            ],
            "source": {"url": f"https://s3.burgerkingrus.ru/menu.pdf#page={page}", "type": "official_pdf",
                       "page": page, "publication_date": "2026-11-03", "retrieved_on": "2026-11-23"},
        }

    dish_rows = [make_row("6 pcs", 82, 240, 173), make_row("12 pcs", 165, 480, 175)]
    kit_rows = [make_row(None, 164, 500, 177)]

    def variants(card, rows):
        return [prepare_variant({**card, "region": None, "market": "RU", "variants": rows},
                                card["id"], row, position) for position, row in enumerate(rows)]

    imported = variants(dish, dish_rows) + variants(kit, kit_rows)
    async with SessionLocal.begin() as db:
        await load_snapshot(db, [dish, kit], imported)
        await load_snapshot(db, [dish, kit], imported)
        assert await db.scalar(select(func.count()).select_from(RestaurantVariant).where(
            RestaurantVariant.card_id.in_([dish["id"], kit["id"]]),
        )) == 3

    account = await enroll(client)
    response = await client.get(PREFIX + "/catalog/search", headers=account[0], params={"q": f"burger {marker}"})
    assert response.status_code == 200, response.text
    assert not response.json()["items"]
    grouped = response.json()["restaurant_items"]
    assert len(grouped) == 2
    portions = next(card for card in grouped if card["kind"] == "dish")["variants"]
    assert [(row["default_quantity"], row["food"]["nutrients"]["kcal"]) for row in portions] == [
        ("82.000", "240.000"), ("165.000", "480.000"),
    ]
    assert len(next(card for card in grouped if card["kind"] == "set")["variants"]) == 1

    chosen = portions[0]
    identifier, food = chosen["id"], chosen["food"]
    forged = {**food, "menu_source": {**food["menu_source"], "url": "https://example.test/menu.pdf"}}
    await push(client, account, operation("food", forged, identifier), expected="validation_error")
    await push(client, account, operation("food", food), expected="validation_error")
    await push(client, account, *operations(food, identifier=identifier, quantity="82"))
    await push(client, account, operation("food", food, identifier))

    new_rows = [make_row("6 pcs", 82, 250, 173), dish_rows[1]]
    async with SessionLocal.begin() as db:
        await load_snapshot(db, [dish], variants(dish, new_rows))
        old = await db.get(RestaurantVariant, UUID(identifier))
        assert not old.active and old.source_row["nutrition"][1]["kcal"] == 290
    # An offline draft may still arrive after a replacement. Previously recorded values stay fixed.
    await push(client, await enroll(client), *operations(food, identifier=identifier, quantity="82"))
    restored = await client.get(PREFIX + "/sync/pull", headers=account[0])
    assert restored.status_code == 200, restored.text
    line, = [line for event in restored.json()["events"] if event["entity_type"] == "meal"
             for line in event["payload"]["lines"]]
    assert line["actual"]["kcal"] == "240.000"
    assert line["food"] == food


@pytest.mark.asyncio
async def test_kilojoule_labels_match_by_exact_energy_before_the_diary_conversion(client, monkeypatch):
    printed = "80"

    async def recognize(*_):
        return ScanResponse(200, {"bases": [{"kind": "100ml", "quantity": "100", "unit": "ml",
            "energy": {"value": printed, "unit": "kJ"}, "protein": "0", "fat": "0", "carb": "4.5"}]})

    monkeypatch.setattr(nutrition_scanner, "call_provider", recognize)
    accounts = [await enroll(client) for _ in range(7)]
    food = {"name": "Drink " + uuid4().hex, "barcode": sample_barcode(), "source": "label_scan",
            "basis": {"quantity": "100", "unit": "ml"},
            "nutrients": {"kcal": "19.120", "protein": "0", "fat": "0", "carb": "4.5"}}
    for index, account in enumerate(accounts[:6]):
        # Both values display as 19.120 kcal. They must still be separate variants.
        printed = "79.999" if index == 4 else "80"
        evidence = {**await scan(client, account, index + 1), "basis_kind": "100ml"}
        await push(client, account, *operations(food, evidence, quantity="40"))
        items = await search(client, accounts[-1], food["barcode"])
        assert len(items) == (1 if index == 5 else 0)
    assert items[0]["food"]["nutrients"]["kcal"] == "19.120"


@pytest.mark.asyncio
async def test_five_independent_scans_publish_and_sixth_account_records_copy(client, monkeypatch):
    async def recognize(*_):
        return label({**NUTRIENTS, "protein": "8.0", "fat": "3.100"})

    monkeypatch.setattr(nutrition_scanner, "call_provider", recognize)
    accounts = [await enroll(client) for _ in range(6)]
    eater = accounts[-1]
    food = {"name": "Oat flakes " + uuid4().hex, "brand": "Fixture", "source": "label_scan",
            "barcode": sample_barcode(), "nutrients": NUTRIENTS}
    barcode = food["barcode"]
    assert (await client.get(PREFIX + "/catalog/search", params={"q": barcode})).status_code == 401
    assert (await client.get(PREFIX + "/catalog/search", headers={"x-test-uid": uuid4().hex},
                             params={"q": barcode})).status_code == 403

    first_evidence = await scan(client, accounts[0], 1)
    first_evidence["barcode_source"] = "ml_kit"
    first_ops = operations(food, first_evidence, quantity="41")
    await push(client, accounts[0], *first_ops)
    await push(client, accounts[0], *first_ops, expected="already_applied")
    different_jpeg = await client.post(
        f"{PREFIX}/label-scans/{first_evidence['scan_id']}/attempts/{uuid4()}",
        headers={**accounts[0][0], "Content-Type": "image/jpeg", "X-Nutrition-Scan-Policy": "1"}, content=photo(8),
    )
    assert different_jpeg.status_code == 409 and different_jpeg.json()["detail"]["code"] == "SCAN_PHOTO_CONFLICT"
    reused_scan = await scan(client, accounts[0], 1, scan_id=first_evidence["scan_id"])
    unrelated = {**food, "name": "Other " + uuid4().hex, "barcode": sample_barcode()}
    await push(client, accounts[0], *operations(unrelated, reused_scan))
    async with SessionLocal() as session:
        assert (await session.scalar(select(SharedCatalogProduct.id).where(
            SharedCatalogProduct.barcode == unrelated["barcode"],
        ))) is None
    await push(client, accounts[0], *operations(food, await scan(client, accounts[0], 7)))
    await push(client, accounts[1], *operations(food, await scan(client, accounts[1], 1)))
    await push(client, accounts[1], *operations(food, await scan(client, accounts[1], 2)))
    await push(client, accounts[2], *operations(food, await scan(client, accounts[2], 3)))
    await push(client, accounts[3], *operations(food, await scan(client, accounts[3], 4)))
    assert await search(client, eater, barcode) == []

    await push(client, accounts[4], *operations(food, await scan(client, accounts[4], 5)))
    (card,) = await search(client, eater, barcode)
    assert card["food"]["source"] == "shared_catalog"
    assert card["food"]["barcode"] == barcode
    assert card["food"]["brand"] == "Fixture"
    assert card["food"]["nutrients"] == {"kcal": "360.000", "protein": "8.000", "fat": "3.100", "carb": "70.000"}
    async with SessionLocal() as session:
        first_vote = await session.scalar(select(SharedCatalogConfirmation).where(
            SharedCatalogConfirmation.scan_id == UUID(first_evidence["scan_id"]),
        ))
        assert first_vote.identity["barcode"] == {"value": barcode, "source": "ml_kit"}
    assert await search(client, eater, food["name"].upper()) == [card]
    assert await search(client, eater, barcode[1:]) == []
    changed = deepcopy(card["food"])
    changed["nutrients"]["protein"] = "9"
    await push(client, eater, operation("food", changed, card["id"]), expected="validation_error")
    await push(client, eater, *operations(card["food"], identifier=card["id"]))
    await push(client, eater, *operations(card["food"], identifier=card["id"], quantity="48"))

    restored = await client.get(PREFIX + "/sync/pull", headers=eater[0])
    assert restored.status_code == 200, restored.text
    assert card["id"] in restored.text
    assert '"source":"shared_catalog"' in restored.text
    assert "label_confirmation" not in restored.text
    owner_pull = await client.get(PREFIX + "/sync/pull", headers=accounts[0][0])
    assert owner_pull.status_code == 200, owner_pull.text
    assert first_evidence["scan_id"] not in owner_pull.text


@pytest.mark.asyncio
async def test_inexact_or_unowned_evidence_keeps_meals_without_publishing(client, monkeypatch):
    food = {"name": "Flakes " + uuid4().hex, "brand": "Fixture", "source": "label_scan", "nutrients": NUTRIENTS}
    accounts = [await enroll(client) for _ in range(6)]

    async def recognize(*_):
        return label(identity={"name": food["name"], "brand": food["brand"]})

    monkeypatch.setattr(nutrition_scanner, "call_provider", recognize)
    await asyncio.gather(*(save_scan(client, account, food, index) for index, account in enumerate(accounts[:4], 20)))
    voter, eater = accounts[4:]
    evidence = await scan(client, voter, 31)
    await push(client, eater, *operations(food, evidence))
    await push(client, voter, *operations({**food, "basis": {"quantity": "100", "unit": "ml"}}, evidence))
    await push(client, voter, *operations(food, {**evidence, "basis_kind": "serving"}))
    await push(client, voter, *operations({**food, "nutrients": {**NUTRIENTS, "protein": "8.001"}}, evidence))
    contradictory = {**food, "brand": "Different"}
    await push(client, voter, *operations(contradictory, evidence))
    async with SessionLocal() as session:
        await session.execute(update(NutritionScanAttempt).where(
            NutritionScanAttempt.scan_id == UUID(evidence["scan_id"]),
        ).values(expires_at=datetime(2020, 1, 1, tzinfo=timezone.utc)))
        await session.commit()
    await push(client, voter, *operations(food, evidence))
    assert await search(client, eater, food["name"]) == []

    food_op, meal_op = operations(food)
    await push(client, voter, food_op, meal_op)
    meal_op["payload"]["lines"][0]["label_confirmation"] = await scan(client, voter, 32)
    await push(client, voter, {**meal_op, "command": "replace", "base_revision": 1, "operation_id": str(uuid4())})
    (card,) = await search(client, eater, food["name"])
    assert "barcode" not in card["food"]

    await push(client, eater, *operations(card["food"], identifier=card["id"]))
    barcode = sample_barcode()
    conflict = {**food, "barcode": barcode, "nutrients": {**NUTRIENTS, "fat": "3.2"}}

    async def recognize_conflict(*_):
        return label(conflict["nutrients"])

    monkeypatch.setattr(nutrition_scanner, "call_provider", recognize_conflict)
    reviewers = [eater, *[await enroll(client) for _ in range(4)]]
    await asyncio.gather(*(save_scan(client, account, conflict, index) for index, account in enumerate(reviewers, 45)))
    assert await search(client, eater, food["name"]) == [card]
    assert await search(client, eater, barcode) == []
    async with SessionLocal() as session:
        product_id = select(SharedCatalogVariant.product_id).where(SharedCatalogVariant.id == UUID(card["id"]))
        receipts = await session.execute(select(SharedCatalogVariant.published_at, func.count()).join(
            SharedCatalogConfirmation, SharedCatalogConfirmation.variant_id == SharedCatalogVariant.id,
        ).where(SharedCatalogVariant.product_id == product_id.scalar_subquery()).group_by(SharedCatalogVariant.id))
        assert sorted((published is not None, votes) for published, votes in receipts) == [(False, 5), (True, 5)]

    monkeypatch.setattr(nutrition_scanner, "call_provider", recognize)
    await save_scan(client, await enroll(client), {**food, "barcode": barcode}, 51)
    (enriched,) = await search(client, eater, barcode)
    assert enriched == {**card, "food": {**card["food"], "barcode": barcode}}
    await push(client, eater, *operations(enriched["food"], identifier=card["id"]))
    await push(client, await enroll(client), *operations(card["food"], identifier=card["id"]))


async def save_scan(client, account, food, index):
    await push(client, account, *operations(food, await scan(client, account, index)))
