import asyncio
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import os
from urllib.parse import urlparse
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest
from sqlalchemy import func, select, update


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1")
        or not urlparse(db_url).path.endswith("_test") or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Nutrition reset tests require a matching localhost *_test PostgreSQL database")

import firebase_admin

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.main import app
from api.nutrition import models
from api.nutrition.adjustment_models import NutritionAdjustmentDecision
from api.nutrition.scanner import ScanResponse
from api.nutrition.shared_catalog_models import SharedCatalogConfirmation, SharedCatalogProduct, SharedCatalogVariant
from api.routers import nutrition, nutrition_scanner
from api.services.models import AppUser, AppUserProfile, BodyMeasurement, UserAnthropometry, UserGoal, WorkoutSession
from app.database import SessionLocal, engine


PREFIX = "/nutrition/v1"
RESET = PREFIX + "/data/reset"
TARGETS = {"expected_revision": 0, "effective_date": "2026-11-22",
           "targets": {"kcal": "2000", "protein": "110", "fat": "65", "carb": "240"}}


@pytest.fixture
async def clients(monkeypatch):
    monkeypatch.setenv("NUTRITION_CURSOR_SECRET", "test-only-cursor-secret-that-is-long-enough")

    async def claims(request: Request):
        uid = request.headers.get("x-test-uid")
        if uid is None:
            raise HTTPException(401)
        return {"uid": uid, "email": f"{uid}@example.test", "email_verified": True}

    monkeypatch.setitem(app.dependency_overrides, get_current_firebase_claims, claims)
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-uid": uuid4().hex}) as a,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-uid": uuid4().hex}) as b,
    ):
        yield a, b
    await engine.dispose()


async def status(client):
    response = await client.get(PREFIX + "/sync/status")
    assert response.status_code == 200, response.text
    return response.json()


async def enroll(client, *, targets=False):
    response = await client.put(PREFIX + "/onboarding/birth-date", json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2000-02-29",
    })
    assert response.json()["access"] == "setup_required"
    if targets:
        response = await client.put(PREFIX + "/onboarding/manual-targets", json=TARGETS)
    else:
        response = await client.put(PREFIX + "/onboarding/diary-only")
    assert response.status_code == 200, response.text
    return response.json()["epoch"]


def reset_request(epoch):
    return {"expected_epoch": epoch, "operation_id": str(uuid4()), "confirmed": True}


def food_operation():
    return {"operation_id": str(uuid4()), "entity_id": str(uuid4()), "entity_type": "food",
            "command": "create", "schema_version": 1, "base_revision": 0,
            "payload": {"name": "Овсянка", "nutrients": {"kcal": "200", "protein": "10", "fat": "5", "carb": "25"}}}


async def push(client, epoch, *operations):
    return await client.post(PREFIX + "/sync/push", json={
        "protocol_version": 1, "epoch": epoch, "operations": list(operations),
    })


def assert_stale(response):
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "epoch_mismatch"


@pytest.mark.asyncio
async def test_reset_clears_owned_private_rows_and_stale_protocol_artifacts(clients):
    a, b = clients
    epoch, other_epoch = await enroll(a, targets=True), await enroll(b, targets=True)
    food = food_operation()
    meal = {**food, "operation_id": str(uuid4()), "entity_id": str(uuid4()), "entity_type": "meal",
            "payload": {"occurred_at": "2026-11-22T20:00:00Z", "diary_date": "2026-11-22", "timezone": "UTC",
                        "category": "dinner", "lines": [{"id": str(uuid4()), "food_id": food["entity_id"],
                        "quantity_g": "150", "food_revision": 1, "food": food["payload"]}]}}
    for client, client_epoch in ((a, epoch), (b, other_epoch)):
        pushed = await push(client, client_epoch, food, meal)
        assert [receipt["status"] for receipt in pushed.json()["receipts"]] == ["applied", "applied"]
        day = await client.put(PREFIX + "/diary/days/2026-11-22", json={"expected_revision": 1, "status": "complete"})
        assert day.status_code == 200, day.text
    pulled = await a.get(PREFIX + "/sync/pull")
    cursor = pulled.json()["next_cursor"]
    bootstrap_request = {"epoch": epoch, "bootstrap_id": str(uuid4())}
    snapshot = (await a.post(PREFIX + "/sync/bootstrap", json=bootstrap_request)).json()

    uid = a.headers["x-test-uid"]
    product_id, variant_id, scan_id, attempt_id = (uuid4() for _ in range(4))
    now = datetime.now(timezone.utc)
    async with SessionLocal.begin() as db:
        owner = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == uid))
        await db.execute(update(AppUserProfile).where(AppUserProfile.app_user_id == owner)
                         .values(gender="female", settings={"units": "kg", "locations": ["gym"]}))
        db.add_all([
            UserAnthropometry(app_user_id=owner, explicit_weight=True, weight=75, source_app="nutrition"),
            BodyMeasurement(app_user_id=owner, metric_key="waist", value=75),
            UserGoal(app_user_id=owner, goal_type="bodyweight", target_value=72),
            WorkoutSession(app_user_id=owner, source="free"),
            SharedCatalogProduct(id=product_id),
        ])
        await db.flush()
        db.add(SharedCatalogVariant(id=variant_id, product_id=product_id, nutrient_key="t" * 64,
                                    food=food["payload"], search_text="test", published_at=now))
        await db.flush()
        db.add(SharedCatalogConfirmation(app_user_id=owner, product_id=product_id, variant_id=variant_id,
                                         scan_id=scan_id, attempt_id=attempt_id, jpeg_sha256="0" * 64, identity={}))
        for old_epoch in (UUID(epoch), uuid4()):
            db.add(NutritionAdjustmentDecision(app_user_id=owner, epoch=old_epoch, proposal_id=uuid4().hex,
                                               kind="adaptive", scope_date=date(2026, 11, 22), goal_revision=1,
                                               accepted=True, decided_at=now, proposal={}, evidence={}))
            db.add(models.NutritionScanAttempt(app_user_id=owner, epoch=old_epoch, scan_id=scan_id,
                                               attempt_id=attempt_id, jpeg_sha256="0" * 64, deadline_at=now,
                                               expires_at=now + timedelta(hours=24), status=200,
                                               result={"identity": {"name": "Private draft"}}))
        for kind in ("dish", "routine", "occurrence"):
            db.add(models.NutritionSavedItem(app_user_id=owner, id=uuid4(), kind=kind, payload={}))

    request = reset_request(epoch)
    response = await a.post(RESET, json=request)
    assert response.status_code == 200, response.text
    gate = response.json()
    assert UUID(gate["epoch"]) != UUID(epoch)
    assert gate == {"access": "setup_required", "birth_date_revision": 1, "protocol_version": 1,
                    "schema_version": 1, "epoch": gate["epoch"], "current_seq": 0, "minimum_available_seq": 0}
    assert gate == await status(a)
    assert (await status(b))["epoch"] == other_epoch
    assert (await b.get(PREFIX + "/export")).json()["goal_history"]
    assert_stale(await push(a, epoch, food))
    assert_stale(await a.get(PREFIX + "/sync/pull", params={"cursor": cursor}))
    assert_stale(await a.post(PREFIX + "/sync/bootstrap", json=bootstrap_request))
    assert_stale(await a.get(PREFIX + f"/sync/bootstrap/{snapshot['snapshot_id']}",
                             params={"page_token": snapshot["page_token"]}))

    async with SessionLocal() as db:
        private = (models.NutritionFood, models.NutritionMeal, models.NutritionMealLine, models.NutritionDay,
                   models.NutritionSavedItem, models.NutritionGoalRevision, NutritionAdjustmentDecision,
                   models.NutritionScanAttempt, models.NutritionReceipt, models.NutritionEvent,
                   models.NutritionSnapshot, models.NutritionSnapshotPage)
        for table in private:
            assert await db.scalar(select(func.count()).select_from(table).where(table.app_user_id == owner)) == 0, table
        for table in (AppUserProfile, UserAnthropometry, BodyMeasurement, UserGoal, WorkoutSession,
                      SharedCatalogConfirmation):
            assert await db.scalar(select(func.count()).select_from(table).where(table.app_user_id == owner)) == 1, table
        assert await db.get(SharedCatalogVariant, variant_id) is not None
        profile = await db.scalar(select(AppUserProfile).where(AppUserProfile.app_user_id == owner))
        assert profile.birth_date == date(2000, 2, 29)
        assert profile.gender == "female"
        assert profile.settings == {"units": "kg", "locations": ["gym"]}
        assert (await db.get(AppUser, owner)).firebase_uid == uid

    ready = await a.put(PREFIX + "/onboarding/diary-only", headers={"X-Nutrition-Epoch": gate["epoch"]})
    assert ready.json()["epoch"] == gate["epoch"]
    fresh_snapshot = (await a.post(PREFIX + "/sync/bootstrap", json={
        "epoch": gate["epoch"], "bootstrap_id": str(uuid4()),
    })).json()
    page = await a.get(PREFIX + f"/sync/bootstrap/{fresh_snapshot['snapshot_id']}",
                       params={"page_token": fresh_snapshot["page_token"]})
    assert [document["entity_type"] for document in page.json()["documents"]] == ["profile"]


@pytest.mark.asyncio
async def test_reset_confirmation_and_replay_are_atomic_under_concurrent_requests(clients):
    a, b = clients
    epoch = await enroll(a)
    other_epoch = await enroll(b)
    request = reset_request(epoch)
    alternative = reset_request(epoch)
    for confirmation in (False, 1, "true"):
        assert (await a.post(RESET, json={**request, "confirmed": confirmation})).status_code == 422
    assert_stale(await a.post(RESET, json=reset_request(other_epoch)))
    concurrent = await asyncio.gather(a.post(RESET, json=request), a.post(RESET, json=request),
                                      a.post(RESET, json=alternative))
    successes = [item for item in concurrent if item.status_code == 200]
    if len(successes) == 1:
        assert [item.status_code for item in concurrent] == [409, 409, 200]
        request = alternative
    else:
        assert [item.status_code for item in concurrent] == [200, 200, 409]
        assert successes[0].json() == successes[1].json()
    gate = successes[0].json()
    assert gate == (await a.post(RESET, json=request)).json()

    new_epoch = gate["epoch"]
    old_headers = {"X-Nutrition-Epoch": request["expected_epoch"]}
    new_headers = {"X-Nutrition-Epoch": new_epoch}
    assert_stale(await a.put(PREFIX + "/onboarding/diary-only", headers=old_headers))
    assert_stale(await a.put(PREFIX + "/onboarding/diary-only"))
    assert_stale(await a.put(PREFIX + "/onboarding/manual-targets", headers=old_headers, json=TARGETS))
    assert_stale(await a.put(PREFIX + "/guided/targets", headers=old_headers, json={
        **TARGETS, "method": "mifflin_st_jeor_v1", "confirmed": True, "sex": "female", "height_cm": "172",
        "weight_kg": "75", "activity": "light", "phase": "maintain", "timezone": "UTC", "applicability": "eligible",
    }))
    assert_stale(await a.put(PREFIX + "/adjustments/decision", headers=old_headers, json={
        "kind": "adaptive", "proposal_id": "f" * 64, "accept": True,
    }))
    ready = await a.put(PREFIX + "/onboarding/diary-only", headers=new_headers)
    assert ready.json()["epoch"] == new_epoch
    assert_stale(await a.put(PREFIX + "/diary/days/2026-11-22", headers=old_headers,
                             json={"expected_revision": 0, "status": "complete"}))
    new_food = food_operation()
    assert (await push(a, new_epoch, new_food)).json()["receipts"][0]["status"] == "applied"
    assert (await a.post(RESET, json=request)).json() == await status(a)
    assert_stale(await a.post(RESET, json={**request, "expected_epoch": new_epoch}))
    assert (await a.get(PREFIX + "/export")).json()["documents"][1]["entity_id"] == new_food["entity_id"]

    assert (await a.post(RESET, json=reset_request(new_epoch))).status_code == 200
    assert_stale(await a.post(RESET, json=request))


@pytest.mark.asyncio
async def test_reset_waits_for_an_in_flight_write_and_removes_its_result(clients, monkeypatch):
    a, _ = clients
    epoch = await enroll(a)
    applied, commit, reset_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    apply_operation = nutrition.apply_operation
    claims = app.dependency_overrides[get_current_firebase_claims]

    async def write_then_pause(*args):
        receipt = await apply_operation(*args)
        applied.set()
        await commit.wait()
        return receipt

    async def record_reset_arrival(request: Request):
        if request.url.path == RESET:
            reset_entered.set()
        return await claims(request)

    monkeypatch.setattr(nutrition, "apply_operation", write_then_pause)
    monkeypatch.setitem(app.dependency_overrides, get_current_firebase_claims, record_reset_arrival)
    food = food_operation()
    write = asyncio.create_task(push(a, epoch, food))
    reset = None
    try:
        await asyncio.wait_for(applied.wait(), timeout=5)
        reset = asyncio.create_task(a.post(RESET, json=reset_request(epoch)))
        await asyncio.wait_for(reset_entered.wait(), timeout=5)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(reset), timeout=0.1)
    finally:
        commit.set()
        written = await asyncio.wait_for(write, timeout=5)
        if reset is not None:
            reset_response = await asyncio.wait_for(reset, timeout=5)

    assert written.json()["receipts"][0]["status"] == "applied"
    assert reset_response.json()["access"] == "setup_required"
    assert_stale(await push(a, epoch, food))
    new_epoch = reset_response.json()["epoch"]
    ready = await a.put(PREFIX + "/onboarding/diary-only", headers={"X-Nutrition-Epoch": new_epoch})
    assert ready.json()["current_seq"] == 0
    exported = (await a.get(PREFIX + "/export")).json()
    assert [item["entity_type"] for item in exported["documents"]] == ["profile"]


@pytest.mark.asyncio
async def test_in_flight_scan_cannot_publish_a_private_result_after_reset(clients, monkeypatch):
    a, _ = clients
    epoch = await enroll(a)
    started, finish = asyncio.Event(), asyncio.Event()

    photo = BytesIO()
    Image.new("RGB", (24, 24)).save(photo, "JPEG")

    async def provider(_jpeg, _key):
        started.set()
        await finish.wait()
        return ScanResponse(200, {"identity": {"name": "Stale product"}})

    monkeypatch.setattr(nutrition_scanner, "call_provider", provider)
    monkeypatch.setenv("NUTRITION_SCAN_OPENROUTER_API_KEY", "test-key")
    path = PREFIX + f"/label-scans/{uuid4()}/attempts/{uuid4()}"
    scan = asyncio.create_task(a.post(path, headers={"X-Nutrition-Epoch": epoch, "Content-Type": "image/jpeg",
                                                     "X-Nutrition-Scan-Policy": "1"}, content=photo.getvalue()))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert len((await a.get(PREFIX + "/label-scan-photos")).json()["items"]) == 1
        gate = (await a.post(RESET, json=reset_request(epoch))).json()
        ready = await a.put(PREFIX + "/onboarding/diary-only", headers={"X-Nutrition-Epoch": gate["epoch"]})
        assert ready.status_code == 200, ready.text
    finally:
        finish.set()
        finished = await asyncio.wait_for(scan, timeout=5)
    assert_stale(finished)
    assert_stale(await a.post(path, headers={"X-Nutrition-Epoch": epoch}))
    assert_stale(await a.post(path + "/identity", headers={"X-Nutrition-Epoch": epoch}))
    assert (await a.get(path)).json() == {"code": "ATTEMPT_UNKNOWN"}
    assert (await a.get(PREFIX + "/label-scan-photos")).json()["items"] == []
