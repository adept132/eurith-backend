import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import os
from urllib.parse import urlparse
from uuid import UUID, uuid4

import firebase_admin
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import delete, select, update


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1") or not urlparse(db_url).path.endswith("_test")
        or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Nutrition catalog review tests require a matching localhost *_test PostgreSQL database")

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.nutrition.models import NutritionFood, NutritionState
from api.nutrition.shared_catalog import search_shared_catalog
from api.nutrition.shared_catalog_models import SharedCatalogConfirmation, SharedCatalogProduct, SharedCatalogVariant
from api.routers.nutrition_shared_catalog import router
from api.routers import nutrition
from api.services.models import AppUser
from app.database import SessionLocal, engine


PREFIX = "/nutrition/v1/catalog/review"
REVIEWER = {"x-test-uid": "catalog-reviewer"}


@pytest.fixture
async def staff_client(monkeypatch):
    monkeypatch.setenv("NUTRITION_CATALOG_REVIEWER_UIDS", "first-reviewer, catalog-reviewer")

    async def verified_claims(request: Request):
        if not (uid := request.headers.get("x-test-uid")):
            raise HTTPException(401)
        return {"uid": uid, "email": f"{uid}@example.test", "email_verified": True}

    app = FastAPI()
    app.include_router(router)
    app.include_router(nutrition.router)
    app.dependency_overrides[get_current_firebase_claims] = verified_claims
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await engine.dispose()


class CatalogFixture:
    def __init__(self):
        self.products = []
        self.owners = []

    async def product(self, sizes):
        identifier = uuid4()
        marker = identifier.hex
        self.products.append(identifier)
        async with SessionLocal.begin() as db:
            db.add(SharedCatalogProduct(id=identifier, brand_key=marker, name_key=marker))
            await db.flush()
            variants = [SharedCatalogVariant(
                id=uuid4(), product_id=identifier, nutrient_key=str(position), search_text=marker,
                published_at=datetime.now(timezone.utc) if position == 0 else None,
                basis_kind="100g" if position == 0 else "serving",
                printed_energy_joules=Decimal("418400") + Decimal(position) / 100,
                food={"name": marker, "source": "shared_catalog", "basis": {"quantity": "100.000", "unit": "g"},
                      "nutrients": {"kcal": "100.000", "protein": "8.000", "fat": "3.000", "carb": "9.000"}},
            ) for position, _ in enumerate(sizes)]
            db.add_all(variants)
        for variant, count in zip(variants, sizes, strict=True):
            for _ in range(count):
                await self.confirm(variant)
        return identifier, variants

    async def confirm(self, variant, *, scan_id=None, legacy=False):
        uid = uuid4().hex
        scan_id = scan_id or uuid4()
        epoch = uuid4()
        digest = sha256(uid.encode()).hexdigest()
        async with SessionLocal.begin() as db:
            owner = AppUser(firebase_uid=uid, email=f"{uid}@example.test")
            db.add(owner)
            await db.flush()
            self.owners.append(owner.id)
            db.add(NutritionState(app_user_id=owner.id, epoch=epoch))
            db.add(SharedCatalogConfirmation(
                app_user_id=owner.id, product_id=variant.product_id, variant_id=variant.id, scan_id=scan_id,
                epoch=None if legacy else epoch, attempt_id=uuid4(), jpeg_sha256=digest,
                identity={"secret": "private-source-detail"},
            ))
        return owner.id, epoch, scan_id, digest


@pytest.fixture
async def catalog(staff_client):
    catalog = CatalogFixture()
    yield catalog
    async with SessionLocal.begin() as db:
        await db.execute(delete(SharedCatalogProduct).where(SharedCatalogProduct.id.in_(catalog.products)))
        await db.execute(delete(AppUser).where(AppUser.id.in_(catalog.owners)))


async def decision(client, variant, action, current):
    return await client.post(f"{PREFIX}/variants/{variant.id}/resolve", headers=REVIEWER, json={
        "action": action, "expected_published_variant_id": str(current.id) if current else None,
    })


def product_entry(response, identifier):
    assert response.status_code == 200, response.text
    return next((item for item in response.json()["items"] if item["product_id"] == str(identifier)), None)


@pytest.mark.asyncio
async def test_review_access_defaults_to_deny_and_requires_exact_firebase_uid(staff_client, monkeypatch):
    assert (await staff_client.get(PREFIX)).status_code == 401
    for uid in ("reviewer", "Catalog-reviewer", "reader"):
        response = await staff_client.get(PREFIX, headers={"x-test-uid": uid})
        assert response.status_code == 403
    monkeypatch.delenv("NUTRITION_CATALOG_REVIEWER_UIDS")
    assert (await staff_client.get(PREFIX, headers=REVIEWER)).status_code == 403


async def enroll_reader(client, headers, catalog):
    root = "/nutrition/v1/onboarding"
    response = await client.put(root + "/birth-date", headers=headers, json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "1994-04-04",
    })
    assert response.status_code == 200
    response = await client.put(root + "/diary-only", headers=headers)
    assert response.status_code == 200
    async with SessionLocal() as db:
        catalog.owners.append(await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == headers["x-test-uid"])))
    return {**headers, "X-Nutrition-Epoch": response.json()["epoch"]}


@pytest.mark.asyncio
async def test_report_idempotency_queue_and_switch(staff_client, catalog):
    identifier, (published, alternative) = await catalog.product((5, 5))
    reader = await enroll_reader(staff_client, {"x-test-uid": "reporter-" + uuid4().hex}, catalog)
    report_path = f"/nutrition/v1/catalog/variants/{published.id}/reports"
    for _ in range(2):
        response = await staff_client.post(report_path, headers=reader, json={"reason": "nutrition"})
        assert response.status_code == 204, response.text
    assert (await staff_client.get(PREFIX + "/access", headers=reader)).json() == {"allowed": False}
    assert (await staff_client.get(PREFIX + "/access", headers=REVIEWER)).json() == {"allowed": True}
    assert (await staff_client.get(PREFIX, headers=reader)).status_code == 403
    pending = await staff_client.get(PREFIX, headers=REVIEWER)
    entry = product_entry(pending, identifier)
    assert entry["variants"][0]["reports"] == [{"reason": "nutrition", "count": 1}]
    assert reader["x-test-uid"] not in pending.text
    assert (await decision(staff_client, alternative, "make_current", published)).status_code == 200
    assert product_entry(await staff_client.get(PREFIX, headers=REVIEWER), identifier) is None
    response = await staff_client.get("/nutrition/v1/catalog/search", params={"q": published.food["name"]}, headers=reader)
    assert [row["id"] for row in response.json()["items"]] == [str(alternative.id)]
    assert response.json()["superseded_ids"] == [str(published.id)]
    assert (await staff_client.post(report_path, headers=reader, json={"reason": "nutrition"})).status_code == 204
    assert product_entry(await staff_client.get(PREFIX, headers=REVIEWER), identifier) is None


@pytest.mark.asyncio
async def test_report_without_alternative_can_be_closed_without_changing_card(staff_client, catalog):
    identifier, (published,) = await catalog.product((5,))
    reader = await enroll_reader(staff_client, {"x-test-uid": "reporter-" + uuid4().hex}, catalog)
    path = f"/nutrition/v1/catalog/variants/{published.id}/reports"
    assert (await staff_client.post(path, headers=reader, json={"reason": "other"})).status_code == 204
    pending = await staff_client.get(PREFIX, headers=REVIEWER)
    assert product_entry(pending, identifier)["published_variant_id"] == str(published.id)
    path = f"{PREFIX}/variants/{published.id}/dismiss-reports"
    assert (await staff_client.post(path, headers=reader)).status_code == 403
    assert (await staff_client.post(path, headers=REVIEWER)).status_code == 204
    assert product_entry(await staff_client.get(PREFIX, headers=REVIEWER), identifier) is None
    assert product_entry(await staff_client.get(PREFIX, headers=REVIEWER, params={"status": "reviewed"}),
                         identifier)["published_variant_id"] == str(published.id)


@pytest.mark.asyncio
async def test_review_queue_reopens_at_five_and_promotion_preserves_personal_food(staff_client, catalog):
    identifier, (published, alternative) = await catalog.product((5, 4))
    owner, _, _, _ = await catalog.confirm(published)
    async with SessionLocal.begin() as db:
        db.add(NutritionFood(app_user_id=owner, id=published.id, name=published.food["name"],
                             kcal=Decimal("100"), details={"source": "shared_catalog"}))

    pending = await staff_client.get(PREFIX, headers=REVIEWER)
    entry = product_entry(pending, identifier)
    assert pending.headers["cache-control"] == "no-store"
    assert entry["published_variant_id"] == str(published.id)
    candidate = next(variant for variant in entry["variants"] if variant["id"] == str(alternative.id))
    assert candidate["confirmation_count"] == 4 and candidate["review_state"] == "pending"
    assert candidate["basis"] == {"kind": "serving", "quantity": "100.000", "unit": "g"}
    assert Decimal(candidate["printed_energy_joules"]) == Decimal("418400.01")
    assert "private-source-detail" not in pending.text
    paged = await staff_client.get(PREFIX, headers=REVIEWER, params={"after": str(identifier), "limit": 1})
    assert product_entry(paged, identifier) is None

    unqualified = await decision(staff_client, alternative, "make_current", published)
    assert unqualified.status_code == 409 and unqualified.json()["detail"]["code"] == "review_not_enough_confirmations"
    kept = await decision(staff_client, alternative, "keep_published", published)
    assert kept.status_code == 200
    assert product_entry(await staff_client.get(PREFIX, headers=REVIEWER), identifier) is None
    reviewed = await staff_client.get(PREFIX, headers=REVIEWER, params={"status": "reviewed"})
    assert product_entry(reviewed, identifier)["published_variant_id"] == str(published.id)

    await catalog.confirm(alternative)
    reopened = product_entry(await staff_client.get(PREFIX, headers=REVIEWER), identifier)
    assert any(variant["review_state"] == "pending" and variant["confirmation_count"] == 5
               for variant in reopened["variants"])
    promoted = await decision(staff_client, alternative, "make_current", published)
    assert promoted.status_code == 200 and promoted.json()["product"]["published_variant_id"] == str(alternative.id)
    assert product_entry(await staff_client.get(PREFIX, headers=REVIEWER), identifier) is None
    async with SessionLocal() as db:
        assert [item["id"] for item in await search_shared_catalog(db, published.food["name"])] == [str(alternative.id)]
        stored = await db.get(NutritionFood, (owner, published.id))
        assert stored.name == published.food["name"] and stored.kcal == Decimal("100")
        old = await db.get(SharedCatalogVariant, published.id)
        assert old.published_at is None and old.review_status == "superseded"
        new = await db.get(SharedCatalogVariant, alternative.id)
        assert new.reviewed_by == REVIEWER["x-test-uid"] and new.reviewed_at is not None


@pytest.mark.asyncio
async def test_promoting_barcodeless_variant_preserves_verified_barcode_lookup(staff_client, catalog):
    identifier, (published, alternative) = await catalog.product((5, 5))
    digits = f"{identifier.int % 10**12:012d}"
    weighted = sum(int(number) * (1 if index % 2 == 0 else 3) for index, number in enumerate(digits))
    barcode = digits + str(-weighted % 10)
    async with SessionLocal.begin() as db:
        product = await db.get(SharedCatalogProduct, identifier)
        product.barcode = barcode
        current = await db.get(SharedCatalogVariant, published.id)
        current.food = {**current.food, "barcode": barcode}

    published_response = await decision(staff_client, alternative, "make_current", published)
    assert published_response.status_code == 200, published_response.text
    async with SessionLocal() as db:
        [item] = await search_shared_catalog(db, barcode)
        assert item["id"] == str(alternative.id)
        assert item["food"]["barcode"] == barcode
        assert item["food"]["nutrients"] == alternative.food["nutrients"]


@pytest.mark.asyncio
async def test_competing_staff_resolutions_preserve_one_current_variant(staff_client, catalog):
    identifier, (published, first, second) = await catalog.product((5, 5, 5))
    responses = await asyncio.gather(
        decision(staff_client, first, "make_current", published),
        decision(staff_client, second, "make_current", published),
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    conflict = next(response for response in responses if response.status_code == 409)
    assert conflict.json()["detail"]["code"] == "review_publication_changed"
    async with SessionLocal() as db:
        live = (await db.scalars(select(SharedCatalogVariant.id).where(
            SharedCatalogVariant.product_id == identifier, SharedCatalogVariant.published_at.is_not(None),
        ))).one()
        assert live in {first.id, second.id}


@pytest.mark.asyncio
async def test_review_evidence_reads_only_saved_live_fragments_and_hides_contributors(staff_client, catalog):
    from api.nutrition.models import NutritionScanMedia

    _, (_, variant) = await catalog.product((5, 0))
    now = datetime.now(timezone.utc)
    scan_id = uuid4()
    first = await catalog.confirm(variant, scan_id=scan_id)
    second = await catalog.confirm(variant, scan_id=scan_id)
    expired = await catalog.confirm(variant)
    draft = await catalog.confirm(variant)
    reset = await catalog.confirm(variant)
    legacy = await catalog.confirm(variant, legacy=True)
    wrong_digest = await catalog.confirm(variant)
    reset_epoch = uuid4()
    async with SessionLocal.begin() as db:
        state = await db.get(NutritionState, reset[0])
        state.epoch = reset_epoch
        for (owner, epoch, scan, digest), label, saved_at, expires_at in (
            (first, b"first-fragment", now, now + timedelta(hours=3)),
            (second, b"second-fragment", now, now + timedelta(hours=3)),
            (expired, b"expired-fragment", now - timedelta(days=30), now - timedelta(seconds=1)),
            (draft, b"draft-fragment", None, now + timedelta(hours=3)),
            (reset, b"old-epoch-fragment", now, now + timedelta(hours=3)),
            ((reset[0], reset_epoch, reset[2], reset[3]), b"reused-id-fragment", now, now + timedelta(hours=3)),
            (legacy, b"legacy-fragment", now, now + timedelta(hours=3)),
            ((*wrong_digest[:3], "0" * 64), b"different-source-fragment", now, now + timedelta(hours=3)),
        ):
            db.add(NutritionScanMedia(app_user_id=owner, epoch=epoch, scan_id=scan, created_at=now,
                                      source_sha256=digest, expires_at=expires_at, saved_at=saved_at,
                                      nutrition_fragment=label, original=b"original-must-not-be-readable"))

    path = f"{PREFIX}/variants/{variant.id}/fragments"
    listing = await staff_client.get(path, headers=REVIEWER)
    assert listing.status_code == 200 and listing.headers["cache-control"] == "no-store"
    assert (await staff_client.get(path, headers={"x-test-uid": "reader"})).status_code == 403
    items = listing.json()["items"]
    assert len(items) == 2
    assert len({item["evidence_id"] for item in items}) == 2
    assert all(item["scan_id"] == str(scan_id) and item["kinds"] == ["nutrition"] for item in items)
    for item in items:
        assert set(item) == {"scan_id", "evidence_id", "expires_at", "kinds"}
        assert UUID(item["evidence_id"]) not in {first[1], second[1]}
    contents = set()
    for item in items:
        url = f"{path}/{scan_id}/{item['evidence_id']}/nutrition"
        response = await staff_client.get(url, headers=REVIEWER)
        assert response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        contents.add(response.content)
        assert (await staff_client.get(url, headers={"x-test-uid": "reader"})).status_code == 403
        assert (await staff_client.get(url.removesuffix("nutrition") + "identity", headers=REVIEWER)).status_code == 404
        assert (await staff_client.get(url.removesuffix("nutrition") + "original", headers=REVIEWER)).status_code == 422
    assert contents == {b"first-fragment", b"second-fragment"}
    async with SessionLocal.begin() as db:
        await db.execute(update(NutritionScanMedia).where(NutritionScanMedia.scan_id == scan_id,
                                                         NutritionScanMedia.app_user_id == first[0]).values(deleted_at=now))
        await db.execute(delete(NutritionScanMedia).where(NutritionScanMedia.scan_id == scan_id,
                                                         NutritionScanMedia.app_user_id == second[0]))
    assert (await staff_client.get(path, headers=REVIEWER)).json()["items"] == []
    for item in items:
        assert (await staff_client.get(f"{path}/{scan_id}/{item['evidence_id']}/nutrition",
                                       headers=REVIEWER)).status_code == 404
