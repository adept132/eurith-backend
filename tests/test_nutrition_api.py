import asyncio
from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import urlparse
from uuid import uuid4
import os

import pytest
from httpx import ASGITransport, AsyncClient


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1")
        or not urlparse(db_url).path.endswith("_test") or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Nutrition integration tests require a matching localhost *_test PostgreSQL database")

import firebase_admin
from fastapi import FastAPI, Request
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.nutrition import admission, ledger, models
from api.routers.nutrition import router
from api.routers.nutrition_guided import router as guided_router
from api.routers.auth import router as auth_router
from api.routers.body import router as body_router
from api.services.models import AppUser, AppUserProfile, UserAnthropometry
from app.database import engine


PREFIX = "/nutrition/v1"


@pytest.fixture
async def clients(monkeypatch):
    monkeypatch.setenv("NUTRITION_CURSOR_SECRET", "test-only-cursor-secret-that-is-long-enough")
    app = FastAPI()
    app.include_router(router)
    app.include_router(guided_router)
    app.include_router(auth_router)
    app.include_router(body_router)

    async def claim(request: Request):
        uid = request.headers["x-test-uid"]
        return {"uid": uid, "email": uid + "@example.test", "email_verified": True}

    app.dependency_overrides[get_current_firebase_claims] = claim
    owner, other = uuid4().hex, uuid4().hex
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-uid": owner}) as a,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-uid": other}) as b,
    ):
        yield a, b
    await engine.dispose()


async def enroll(client):
    assert (await client.put(PREFIX + "/onboarding/birth-date", json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2000-02-29",
    })).status_code == 200
    result = await client.put(PREFIX + "/onboarding/diary-only")
    assert result.status_code == 200
    assert result.json()["mode"] == "diary_only"
    return result.json()["epoch"]


def operation(kind, payload):
    return {"operation_id": str(uuid4()), "entity_id": str(uuid4()), "entity_type": kind,
            "command": "create", "schema_version": 1, "base_revision": 0, "payload": payload}


def food_operation():
    return operation("food", {"name": "Oats", "nutrients": {
        "kcal": "200", "protein": "10", "fat": "5", "carb": "25",
    }})


def meal_operation(food):
    return operation("meal", {"occurred_at": "2026-11-22T20:00:00Z", "diary_date": "2026-11-22",
                             "timezone": "Europe/Moscow", "category": "dinner", "lines": [{
        "id": str(uuid4()), "food_id": food["entity_id"], "quantity_g": "150",
        "food_revision": 1, "food": food["payload"],
    }]})


def meal_change(meal, command, payload=None, revision=1):
    return {**meal, "entity_type": "meal", "operation_id": str(uuid4()), "command": command,
            "base_revision": revision, "payload": payload if payload is not None else {}}


def staple_meal_operation(name="White long-grain rice, dry"):
    meal = meal_operation({"entity_id": "3fbe7548-591e-40e2-88f4-0000002655fd", "payload": {
        "name": name, "nutrients": {"kcal": "370.00", "protein": "7.040", "fat": "1.03", "carb": "80.3"},
    }})
    meal["payload"]["lines"][0]["catalog_fdc_id"] = 2512381
    return meal


async def push(client, epoch, *items):
    return await client.post(PREFIX + "/sync/push", json={
        "protocol_version": 1, "epoch": epoch, "operations": list(items),
    })


@pytest.mark.asyncio
async def test_shared_account_and_age_recheck(clients):
    a, _ = clients
    assert (await a.get("/auth/me")).status_code == 200
    assert (await a.get(PREFIX + "/sync/status")).json()["access"] == "birth_date_required"
    assert (await a.put(PREFIX + "/onboarding/diary-only")).status_code == 403
    epoch = await enroll(a)
    changed = await a.put(PREFIX + "/onboarding/birth-date", json={
        "action": "correct", "expected_birth_date_revision": 1, "birth_date": "2020-01-01",
    })
    assert changed.json()["access"] == "underage"
    assert (await push(a, epoch, food_operation())).status_code == 403
    assert (await a.get(PREFIX + "/sync/pull")).status_code == 403


@pytest.mark.asyncio
async def test_shared_birth_date_confirmation_and_coming_of_age(clients, monkeypatch):
    a, _ = clients
    auth = await a.get("/auth/me")
    owner = auth.json()["id"]

    class Clock(datetime):
        current = datetime(2026, 11, 22, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)

    monkeypatch.setattr(admission, "datetime", Clock)
    path = PREFIX + "/onboarding/birth-date"
    assert (await a.put(path, json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2026-11-23",
    })).status_code == 422
    async with AsyncSession(engine) as db:
        await db.execute(update(AppUserProfile).where(AppUserProfile.app_user_id == owner).values(
            birth_date=date(2008, 11, 23), birth_date_revision=1))
        await db.commit()
    pending = (await a.get(PREFIX + "/sync/status")).json()
    assert pending["access"] == "birth_date_confirmation_required"
    assert pending["birth_date"] == "2008-11-23"
    assert (await a.put(path, json={"action": "confirm", "expected_birth_date_revision": 0})).status_code == 409
    body = {"action": "confirm", "expected_birth_date_revision": 1}
    confirmed = (await a.put(path, json=body)).json()
    assert confirmed["access"] == "underage"
    assert (await a.put(path, json=body)).json() == confirmed
    Clock.current = datetime(2026, 11, 23, tzinfo=timezone.utc)
    assert (await a.get(PREFIX + "/sync/status")).json()["access"] == "setup_required"


@pytest.mark.asyncio
async def test_duplicate_commit_paged_pull_and_restore(clients):
    a, b = clients
    epoch = await enroll(a)
    food = food_operation()
    meal = meal_operation(food)
    assert (await push(a, epoch, meal)).json()["receipts"][0]["status"] == "dependency_missing"
    assert (await push(a, epoch, food)).json()["receipts"][0]["result_seq"] == 1
    one, two = await asyncio.gather(push(a, epoch, meal), push(a, epoch, meal))
    receipts = [response.json()["receipts"][0] for response in (one, two)]
    assert {receipt["status"] for receipt in receipts} == {"applied", "already_applied"}
    assert {receipt["result_seq"] for receipt in receipts} == {2}
    assert (await push(a, epoch, {**meal, "entity_id": str(uuid4())})).json()["receipts"][0]["status"] == "operation_id_reused"
    first = (await a.get(PREFIX + "/sync/pull", params={"limit": 2})).json()
    assert [event["entity_type"] for event in first["events"]] == ["food", "meal"]
    assert first["events"][1]["transaction_event_count"] == 2
    tail = (await a.get(PREFIX + "/sync/pull", params={"cursor": first["next_cursor"]})).json()
    assert [event["entity_type"] for event in tail["events"]] == ["day"]
    snap = (await a.post(PREFIX + "/sync/bootstrap", json={
        "epoch": epoch, "bootstrap_id": str(uuid4()),
    })).json()
    path = PREFIX + "/sync/bootstrap/" + snap["snapshot_id"]
    page = {"page_token": snap["page_token"]}
    docs = (await a.get(path, params=page)).json()["documents"]
    restored = next(doc for doc in docs if doc["entity_type"] == "meal")
    assert restored["entity_id"] == meal["entity_id"]
    assert restored["payload"]["lines"][0]["actual"]["kcal"] == "300.000"
    await enroll(b)
    assert (await b.get(path, params=page)).status_code == 400
    assert (await push(a, str(uuid4()), food)).status_code == 409


@pytest.mark.asyncio
async def test_day_status_is_explicit_and_meal_invalidates_a_completed_day(clients):
    a, b = clients
    path = PREFIX + "/diary/days/2026-11-22"
    complete = {"expected_revision": 0, "status": "complete"}
    assert (await a.put(path, json=complete)).status_code == 403
    epoch = await enroll(a)
    assert (await a.get(PREFIX + "/sync/pull")).json()["events"] == []

    completed = (await a.put(path, json=complete)).json()
    assert completed == {
        "entity_type": "day", "entity_id": "2026-11-22", "revision": 1, "payload": {"status": "complete"},
    }
    assert (await a.put(path, json={**complete, "expected_revision": 1})).json() == completed
    assert (await a.put(path, json=complete)).status_code == 409
    assert (await b.put(path, json=complete)).status_code == 403

    food = food_operation()
    await push(a, epoch, food, meal_operation(food))
    stale = await a.put(path, json={**complete, "expected_revision": 1})
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "day_revision_conflict"
    events = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    assert [(event["entity_type"], event["seq"]) for event in events] == [
        ("day", 1), ("food", 2), ("meal", 3), ("day", 3),
    ]
    assert events[-1]["payload"] == {"status": "partial"}
    assert events[-1]["revision"] == 2
    assert (await a.put(path, json={**complete, "expected_revision": 2})).json()["revision"] == 3
    assert (await a.put(path, json={"status": "partial", "expected_revision": 3})).json()["payload"] == {"status": "partial"}


@pytest.mark.asyncio
async def test_meal_replacement_moves_historical_dates_and_resets_both_days(clients):
    a, b = clients
    epoch = await enroll(a)
    food = food_operation()
    meal = meal_operation(food)
    meal["payload"]["lines"].extend(meal_operation(food)["payload"]["lines"])
    assert (await push(a, epoch, food, meal)).json()["receipts"][-1]["status"] == "applied"
    unsupported = {**food, "command": "delete", "base_revision": 1, "payload": {}}
    assert (await push(a, epoch, unsupported)).status_code == 422
    earlier, later = "2026-11-21", "2026-11-22"
    for day, revision in ((earlier, 0), (later, 1)):
        assert (await a.put(PREFIX + "/diary/days/" + day, json={
            "status": "complete", "expected_revision": revision,
        })).status_code == 200
    replacement = deepcopy(meal["payload"])
    replacement.update(occurred_at="2026-11-21T20:00:00Z", diary_date=earlier, category="snack")
    del replacement["lines"][1]
    replacement["lines"][0]["quantity_g"] = "125"
    edit = meal_change(meal, "replace", replacement)
    assert (await push(b, await enroll(b), edit)).json()["receipts"][0]["status"] == "revision_conflict"
    forged = deepcopy(replacement)
    forged["lines"][0]["food"]["nutrients"]["fat"] = "4"
    assert (await push(a, epoch, meal_change(meal, "replace", forged))).json()["receipts"][0]["status"] == "validation_error"
    assert (await a.get(PREFIX + "/sync/status")).json()["current_seq"] == 4

    concurrent = meal_change(meal, "replace", replacement)
    one, two = await asyncio.gather(push(a, epoch, edit), push(a, epoch, concurrent))
    receipts = [response.json()["receipts"][0] for response in (one, two)]
    assert {receipt["status"] for receipt in receipts} == {"applied", "revision_conflict"}
    winner = edit if receipts[0]["status"] == "applied" else concurrent
    repeated = (await push(a, epoch, winner)).json()["receipts"][0]
    assert (repeated["status"], repeated["result_seq"], repeated["result_revision"]) == ("already_applied", 5, 2)

    events = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    transaction = [event for event in events if event["seq"] == 5]
    assert [event["entity_type"] for event in transaction] == ["meal", "day", "day"]
    assert {event["transaction_event_count"] for event in transaction} == {3}
    assert [(event["entity_id"], event["revision"], event["payload"]["status"]) for event in transaction[1:]] == [
        (earlier, 2, "partial"), (later, 3, "partial"),
    ]
    snap = (await a.post(PREFIX + "/sync/bootstrap", json={"epoch": epoch, "bootstrap_id": str(uuid4())})).json()
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    restored, = [document for document in page["documents"] if document["entity_type"] == "meal"]
    assert (restored["revision"], restored["payload"]["category"], restored["payload"]["diary_date"]) == (2, "snack", earlier)
    line, = restored["payload"]["lines"]
    assert (line["quantity_g"], line["actual"]["kcal"]) == ("125.000", "250.000")
    removal = meal_change(meal, "delete", revision=2)
    receipt = (await push(a, epoch, removal)).json()["receipts"][0]
    assert (receipt["status"], receipt["result_seq"], receipt["result_revision"]) == ("applied", 6, 3)
    delta = (await a.get(PREFIX + "/sync/pull", params={"cursor": page["resume_cursor"]})).json()["events"]
    assert [(event["entity_type"], event["seq"], event["revision"]) for event in delta] == [("meal", 6, 3), ("day", 6, 3)]
    assert delta[0]["payload"] == {"deleted": True}


def manual_targets_request():
    return {"expected_revision": 0, "effective_date": "2026-11-22",
            "targets": {"kcal": "2150.5", "protein": "120", "fat": "65", "carb": "0"}}


@pytest.mark.asyncio
async def test_manual_targets_complete_onboarding_and_obey_age_gate(clients):
    a, b = clients
    path = PREFIX + "/onboarding/manual-targets"
    request = manual_targets_request()
    assert (await a.put(path, json=request)).status_code == 403
    birth_date_path = PREFIX + "/onboarding/birth-date"
    checked = await a.put(birth_date_path, json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2000-02-29",
    })
    assert checked.json()["access"] == "setup_required"
    for bad_target in ({"kcal": "0"}, {"fat": "-1"}, {"carb": None}):
        invalid = {**request, "targets": {**request["targets"], **bad_target}}
        assert (await a.put(path, json=invalid)).status_code == 422
    result = await a.put(path, json=request)
    assert result.status_code == 200
    status = result.json()
    goal = status["goal"]
    assert status["access"] == "ready" and status["mode"] == "manual"
    assert goal["revision"] == 1 and goal["effective_date"] == request["effective_date"]
    assert goal["targets"] == {"kcal": "2150.500", "protein": "120.000", "fat": "65.000", "carb": "0.000"}
    assert (await a.get(PREFIX + "/sync/status")).json() == status
    await enroll(b)
    assert "goal" not in (await b.get(PREFIX + "/sync/status")).json()

    correction = await a.put(birth_date_path, json={
        "action": "correct", "expected_birth_date_revision": 1, "birth_date": "2020-01-01",
    })
    assert correction.json()["access"] == "underage" and "goal" not in correction.json()
    assert (await a.put(path, json=request)).status_code == 403
    assert "goal" not in (await a.get(PREFIX + "/sync/status")).json()


@pytest.mark.asyncio
async def test_manual_revisions_preserve_diary_and_restore_active_goal(clients):
    a, _ = clients
    path = PREFIX + "/onboarding/manual-targets"
    original_epoch = await enroll(a)
    owner = (await a.get("/auth/me")).json()["id"]
    assert "goal" not in (await a.get(PREFIX + "/sync/status")).json()
    food = food_operation()
    meal = meal_operation(food)
    assert (await push(a, original_epoch, food, meal)).json()["receipts"][-1]["status"] == "applied"
    request = manual_targets_request()
    initial = (await a.put(path, json=request)).json()
    assert initial["epoch"] == original_epoch
    assert (await a.put(path, json={**request, "expected_revision": 1})).json() == initial
    stale = await a.put(path, json=request)
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "goal_revision_conflict"
    second = (await a.put(path, json={**request, "effective_date": "2026-11-23", "expected_revision": 1,
                                       "targets": {**request["targets"], "kcal": "2200"}})).json()
    goal = second["goal"]
    assert goal["revision"] == 2 and goal["id"] != initial["goal"]["id"]
    assert goal["effective_date"] == "2026-11-23" and goal["targets"]["kcal"] == "2200.000"
    assert (await a.get(PREFIX + "/sync/status")).json() == second
    assert (await a.put(PREFIX + "/onboarding/diary-only")).json() == second
    events = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    assert [(event["seq"], event["payload"]["active_goal_plan_id"]) for event in events
            if event["entity_type"] == "profile"] == [(3, initial["goal"]["id"]), (4, goal["id"])]
    snap = (await a.post(PREFIX + "/sync/bootstrap", json={
        "epoch": original_epoch, "bootstrap_id": str(uuid4()),
    })).json()
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    by_kind = {doc["entity_type"]: doc for doc in page["documents"]}
    assert by_kind["profile"]["payload"]["active_goal_plan_id"] == goal["id"]
    assert by_kind["meal"]["entity_id"] == meal["entity_id"]
    assert by_kind["meal"]["payload"]["lines"][0]["actual"]["kcal"] == "300.000"
    async with AsyncSession(engine) as db:
        revisions = (await db.scalars(select(models.NutritionGoalRevision).where(
            models.NutritionGoalRevision.app_user_id == owner).order_by(models.NutritionGoalRevision.revision))).all()
        assert [revision.kcal for revision in revisions] == [Decimal("2150.500"), Decimal("2200.000")]
        assert [revision.effective_date for revision in revisions] == [date(2026, 11, 22), date(2026, 11, 23)]




@pytest.mark.asyncio
async def test_goal_history_retains_the_preceding_baseline_and_future_plan(clients, monkeypatch):
    a, _ = clients

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 23, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(admission, "datetime", Clock)
    await enroll(a)
    request = manual_targets_request()
    dates = ["2026-09-01", "2026-10-05", "2026-11-20", "2026-11-30"]
    for revision, effective_date in enumerate(dates):
        response = await a.put(PREFIX + "/onboarding/manual-targets", json={
            **request, "effective_date": effective_date, "expected_revision": revision,
        })
        assert response.status_code == 200
    status = (await a.get(PREFIX + "/sync/status")).json()
    assert status["goal"]["effective_date"] == "2026-11-30"
    assert [goal["effective_date"] for goal in status["goal_history"]] == dates[1:]




@pytest.mark.asyncio
async def test_catalog_meal_sync_and_restore_without_personal_copy(clients):
    a, _ = clients
    epoch = await enroll(a)
    staple_meal = staple_meal_operation()
    assert (await push(a, epoch, staple_meal)).json()["receipts"][0]["status"] == "applied"
    assert (await push(a, epoch, staple_meal)).json()["receipts"][0]["status"] == "already_applied"
    delta = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    assert [event["entity_type"] for event in delta] == ["meal", "day"]

    personal_food = food_operation()
    mixed_meal = staple_meal_operation("Рис белый длиннозёрный, сухой")
    mixed_meal["payload"]["lines"].extend(meal_operation(personal_food)["payload"]["lines"])
    assert [receipt["status"] for receipt in (await push(a, epoch, personal_food, mixed_meal)).json()["receipts"]] == [
        "applied", "applied",
    ]

    snap = (await a.post(PREFIX + "/sync/bootstrap", json={
        "epoch": epoch, "bootstrap_id": str(uuid4()),
    })).json()
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    documents = page["documents"]
    assert [doc["entity_id"] for doc in documents if doc["entity_type"] == "food"] == [personal_food["entity_id"]]
    meals = {doc["entity_id"]: doc["payload"]["lines"] for doc in documents if doc["entity_type"] == "meal"}
    english_line, = meals[staple_meal["entity_id"]]
    russian_line, personal_line = meals[mixed_meal["entity_id"]]
    assert english_line["food"]["name"] == "White long-grain rice, dry"
    assert russian_line["food"]["name"] == "Рис белый длиннозёрный, сухой"
    for line in (english_line, russian_line):
        assert line["source"] == "catalog"
        assert line["catalog_fdc_id"] == 2512381
        assert line["food_id"] == "3fbe7548-591e-40e2-88f4-0000002655fd"
        assert line["food_revision"] == 1
        assert (line["base_quantity"], line["base_unit"], line["quantity_g"]) == ("100", "g", "150.000")
        assert line["actual"] == {"kcal": "555.000", "protein": "10.560", "fat": "1.545", "carb": "120.450"}
    assert personal_line["source"] == "manual"
    assert "catalog_fdc_id" not in personal_line
    assert personal_line["actual"]["kcal"] == "300.000"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"food_id": "3fbe7548-591e-40e2-88f4-0000002655fe"},
    {"catalog_fdc_id": 999_999_999, "food_id": "3fbe7548-591e-40e2-88f4-00003b9ac9ff"},
    {"catalog_fdc_id": 0},
    {"catalog_fdc_id": "2512381"},
    {"food_revision": 2},
    {"food": {"name": "White rice", "nutrients": {"kcal": "370", "protein": "7.04", "fat": "1.03", "carb": "80.3"}}},
    {"food": {"name": "White long-grain rice, dry", "nutrients": {
        "kcal": "370.001", "protein": "7.04", "fat": "1.03", "carb": "80.3",
    }}},
], ids=["wrong-uuid", "unknown-fdc-id", "zero-fdc-id", "string-fdc-id", "wrong-revision", "wrong-name", "wrong-nutrients"])
async def test_rejects_tampered_catalog_line(clients, changes):
    a, _ = clients
    epoch = await enroll(a)
    meal = staple_meal_operation()
    meal["payload"]["lines"][0].update(changes)
    response = await push(a, epoch, meal)
    assert response.json()["receipts"][0]["status"] == "validation_error"
    assert (await a.get(PREFIX + "/sync/pull")).json()["events"] == []


async def save_routine(client, epoch, unit="g"):
    food = food_operation()
    if unit != "g":
        food["payload"].update(basis={"quantity": "100", "unit": unit}, source="label_scan")
    first_item = meal_operation(food)["payload"]["lines"][0]
    amount_field = "quantity_g" if unit == "g" else "quantity"
    if unit != "g":
        first_item["quantity"] = first_item.pop("quantity_g")
    second_item = {**first_item, "id": str(uuid4()), amount_field: "101.001"}
    dishes = [operation("dish", {"name": name, "items": [item]}) for name, item in (
        ("Large oats", first_item), ("Small oats", second_item),
    )]
    routine = operation("routine", {
        "name": "Sunday dinner", "timezone": "Europe/Moscow", "category": "dinner", "days": [7],
        "variants": [{"id": str(uuid4()), "dish_id": dish["entity_id"]} for dish in dishes],
    })
    routine["entity_id"] = "5ef5ee1b-1e80-4826-bb41-437fdeadbeef"
    result = await push(client, epoch, food, *dishes, routine)
    assert result.status_code == 200
    assert [receipt["status"] for receipt in result.json()["receipts"]] == ["applied"] * 4
    return food, dishes, routine


def routine_occurrence(food, routine):
    meal = meal_operation(food)["payload"]
    line = meal["lines"][0]
    if food["payload"].get("basis", {}).get("unit", "g") == "g":
        line["quantity_g"] = "50.501"
    else:
        del line["quantity_g"]
        line["quantity"] = "50.501"
    occurrence = operation("occurrence", {
        "routine_id": routine["entity_id"], "diary_date": "2026-11-22", "occurred_at": "2026-11-22T20:00:00Z",
        "variant_id": routine["payload"]["variants"][1]["id"], "portion_factor": "0.50", "meal": meal,
    })
    occurrence["entity_id"] = "5ef5ee1b-1e80-4826-bb41-437f01352902"
    return occurrence


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", ["g", "ml"])
async def test_saved_dishes_routine_confirm_skip_and_restore_without_duplicates(clients, unit):
    a, b = clients
    epoch = await enroll(a)
    food, dishes, routine = await save_routine(a, epoch, unit)
    assert (await push(b, await enroll(b), routine)).json()["receipts"][0]["status"] == "dependency_missing"

    occurrence = routine_occurrence(food, routine)
    second_device = {**occurrence, "operation_id": str(uuid4())}
    results = await asyncio.gather(push(a, epoch, occurrence), push(a, epoch, second_device))
    receipts = [result.json()["receipts"][0] for result in results]
    assert {receipt["status"] for receipt in receipts} == {"applied", "occurrence_conflict"}
    successful_request = occurrence if receipts[0]["status"] == "applied" else second_device
    assert (await push(a, epoch, successful_request)).json()["receipts"][0]["status"] == "already_applied"

    skip = operation("occurrence", {
        "routine_id": routine["entity_id"], "diary_date": "2026-11-29", "occurred_at": "2026-11-29T20:00:00Z",
        "variant_id": None, "portion_factor": None, "meal": None,
    })
    skip["entity_id"] = "5ef5ee1b-1e80-4826-bb41-437f01352909"
    assert (await push(a, epoch, skip)).json()["receipts"][0]["status"] == "applied"
    after_skip = deepcopy(second_device)
    after_skip.update({"entity_id": skip["entity_id"], "operation_id": str(uuid4())})
    for field in ("diary_date", "occurred_at"):
        after_skip["payload"][field] = skip["payload"][field]
        after_skip["payload"]["meal"][field] = skip["payload"][field]
    assert (await push(a, epoch, after_skip)).json()["receipts"][0]["status"] == "occurrence_conflict"

    delta = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    assert [event["entity_type"] for event in delta] == [
        "food", "dish", "dish", "routine", "meal", "day", "occurrence", "occurrence",
    ]
    assert {(event["seq"], event["transaction_event_count"]) for event in delta[4:7]} == {(5, 3)}
    assert (delta[7]["seq"], delta[7]["transaction_event_count"]) == (6, 1)

    snap = (await a.post(PREFIX + "/sync/bootstrap", json={"epoch": epoch, "bootstrap_id": str(uuid4())})).json()
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    restored = {(doc["entity_type"], doc["entity_id"]): doc["payload"] for doc in page["documents"]}
    amount_field = "quantity_g" if unit == "g" else "quantity"
    assert restored[("dish", dishes[1]["entity_id"])]["items"][0][amount_field] == "101.001"
    assert restored[("routine", routine["entity_id"])] == routine["payload"]
    assert restored[("occurrence", occurrence["entity_id"])] == {
        "status": "confirmed", "routine_id": routine["entity_id"], "diary_date": "2026-11-22",
        "variant_id": occurrence["payload"]["variant_id"], "portion_factor": "0.500", "meal_id": occurrence["entity_id"],
    }
    assert restored[("occurrence", skip["entity_id"])] == {
        "status": "skipped", "routine_id": routine["entity_id"], "diary_date": "2026-11-29",
        "variant_id": None, "portion_factor": None, "meal_id": None,
    }
    assert [key for key in restored if key[0] == "meal"] == [("meal", occurrence["entity_id"])]
    assert restored[("meal", occurrence["entity_id"])]["lines"][0]["actual"]["kcal"] == "101.002"


@pytest.mark.asyncio
@pytest.mark.parametrize("base,unit,amount,expected", [
    ("100", "g", "150", "300.000"),
    ("30", "g", "45", "300.000"),
    ("100", "ml", "150", "300.000"),
    ("33.5", "ml", "67", "400.000"),
    ("1", "serving", "1.5", "300.000"),
])
async def test_label_basis_and_actual_amount_restore_in_original_unit(clients, base, unit, amount, expected):
    a, _ = clients
    epoch = await enroll(a)
    food = food_operation()
    food["payload"].update(basis={"quantity": base, "unit": unit}, source="label_scan", barcode="0123456789012")
    meal = meal_operation(food)
    item = meal["payload"]["lines"][0]
    amount_field = "quantity_g" if unit == "g" else "quantity"
    item.pop("quantity_g")
    item[amount_field] = amount
    normalized_base = f"{Decimal(base):.3f}"
    item["food"] = {**food["payload"], "basis": {"quantity": normalized_base, "unit": unit}}
    assert [receipt["status"] for receipt in (await push(a, epoch, food, meal)).json()["receipts"]] == ["applied"] * 2

    snap = (await a.post(PREFIX + "/sync/bootstrap", json={"epoch": epoch, "bootstrap_id": str(uuid4())})).json()
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    restored = {doc["entity_type"]: doc["payload"] for doc in page["documents"]}
    line = restored["meal"]["lines"][0]
    assert line["source"] == "label_scan"
    assert line["food"] == restored["food"]
    assert restored["food"]["source"] == "label_scan"
    assert restored["food"]["barcode"] == "0123456789012"
    assert restored["food"]["basis"] == {"quantity": normalized_base, "unit": unit}
    assert (line["base_quantity"], line["base_unit"]) == (normalized_base, unit)
    assert line[amount_field] == f"{Decimal(amount):.3f}"
    assert (set(line) & {"quantity", "quantity_g"}) == {amount_field}
    assert line["actual"]["kcal"] == expected


@pytest.mark.asyncio
async def test_label_meal_rejects_mismatched_basis_or_amount_field(clients):
    a, _ = clients
    epoch = await enroll(a)
    food = food_operation()
    food["payload"].update(basis={"quantity": "100", "unit": "ml"}, source="label_scan")
    assert (await push(a, epoch, food)).json()["receipts"][0]["status"] == "applied"

    sent_as_grams = meal_operation(food)
    both_fields = deepcopy(sent_as_grams)
    both_fields["payload"]["lines"][0]["quantity"] = "150"
    wrong_amount = deepcopy(sent_as_grams)
    line = wrong_amount["payload"]["lines"][0]
    line["quantity"] = line.pop("quantity_g")
    line["food"]["basis"]["quantity"] = "99.999"
    wrong_unit = deepcopy(sent_as_grams)
    wrong_unit["payload"]["lines"][0]["food"]["basis"]["unit"] = "g"
    for invalid in (sent_as_grams, both_fields, wrong_amount, wrong_unit):
        assert (await push(a, epoch, invalid)).json()["receipts"][0]["status"] == "validation_error"
    assert [event["entity_type"] for event in (await a.get(PREFIX + "/sync/pull")).json()["events"]] == ["food"]


@pytest.mark.asyncio
async def test_tampered_routine_confirmation_does_not_write_occurrence_meal_or_day(clients):
    a, _ = clients
    epoch = await enroll(a)
    food, _, routine = await save_routine(a, epoch)
    valid = routine_occurrence(food, routine)

    bad_quantity = deepcopy(valid)
    bad_quantity["payload"]["meal"]["lines"][0]["quantity_g"] = "50.500"
    bad_snapshot = deepcopy(valid)
    bad_snapshot["payload"]["meal"]["lines"][0]["food"]["nutrients"]["kcal"] = "199"
    wrong_category = deepcopy(valid)
    wrong_category["payload"]["meal"]["category"] = "lunch"
    wrong_time = deepcopy(valid)
    wrong_time["payload"]["occurred_at"] = "2026-11-22T19:00:00Z"
    unexpected_day = deepcopy(valid)
    unexpected_day["entity_id"] = "5ef5ee1b-1e80-4826-bb41-437f01352903"
    unexpected_day["payload"].update({"diary_date": "2026-11-23", "occurred_at": "2026-11-23T20:00:00Z"})
    unexpected_day["payload"]["meal"].update({"diary_date": "2026-11-23", "occurred_at": "2026-11-23T20:00:00Z"})
    wrong_variant = deepcopy(valid)
    wrong_variant["payload"]["variant_id"] = str(uuid4())
    incomplete_skip = deepcopy(valid)
    incomplete_skip["payload"]["meal"] = None
    for invalid in (bad_quantity, bad_snapshot, wrong_category, wrong_time, unexpected_day, wrong_variant, incomplete_skip,
                    {**valid, "entity_id": str(uuid4())}):
        response = await push(a, epoch, invalid)
        assert response.json()["receipts"][0]["status"] == "validation_error"

    before = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    assert [event["entity_type"] for event in before] == ["food", "dish", "dish", "routine"]
    assert (await push(a, epoch, valid)).json()["receipts"][0]["result_seq"] == 5


@pytest.mark.asyncio
async def test_confirmation_rolls_back_flushed_meal_when_saving_occurrence_fails(clients, monkeypatch):
    a, _ = clients
    epoch = await enroll(a)
    owner = (await a.get("/auth/me")).json()["id"]
    food, _, routine = await save_routine(a, epoch)
    occurrence = routine_occurrence(food, routine)

    def reject_occurrence(db, owner, operation, payload):
        assert operation.entity_type == "occurrence"
        raise RuntimeError("injected occurrence write failure")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "record_saved_item", reject_occurrence)
        with pytest.raises(RuntimeError, match="injected occurrence write failure"):
            await push(a, epoch, occurrence)

    async with AsyncSession(engine) as db:
        for model in (models.NutritionMeal, models.NutritionMealLine, models.NutritionDay):
            count = await db.scalar(select(func.count()).select_from(model).where(model.app_user_id == owner))
            assert count == 0
    assert (await push(a, epoch, occurrence)).json()["receipts"][0]["result_seq"] == 5


@pytest.mark.asyncio
async def test_delete_meal_from_routine_skips_occurrence_and_cannot_resurrect(clients):
    a, _ = clients
    epoch = await enroll(a)
    owner = (await a.get("/auth/me")).json()["id"]
    food, _, routine = await save_routine(a, epoch)
    occurrence = routine_occurrence(food, routine)
    assert (await push(a, epoch, occurrence)).json()["receipts"][0]["status"] == "applied"
    meal = {**occurrence, "entity_type": "meal", "payload": occurrence["payload"]["meal"]}
    assert (await a.put(PREFIX + "/diary/days/2026-11-22", json={
        "status": "complete", "expected_revision": 1,
    })).status_code == 200
    edit = meal_change(meal, "replace", meal["payload"])
    assert (await push(a, epoch, edit)).json()["receipts"][0]["status"] == "validation_error"
    bad_delete = meal_change(meal, "delete", {"payload": "unexpected"})
    assert (await push(a, epoch, bad_delete)).json()["receipts"][0]["status"] == "validation_error"

    removal = meal_change(meal, "delete")
    receipt = (await push(a, epoch, removal)).json()["receipts"][0]
    assert (receipt["status"], receipt["result_seq"], receipt["result_revision"]) == ("applied", 7, 2)
    repeat = (await push(a, epoch, removal)).json()["receipts"][0]
    assert (repeat["status"], repeat["result_seq"], repeat["result_revision"]) == ("already_applied", 7, 2)
    for attempt in (meal_change(meal, "delete", revision=2), meal_change(meal, "replace", meal["payload"], revision=2),
                    {**meal, "operation_id": str(uuid4())}):
        assert (await push(a, epoch, attempt)).json()["receipts"][0]["status"] == "revision_conflict"
    assert (await push(a, epoch, {**occurrence, "operation_id": str(uuid4())})).json()["receipts"][0]["status"] == "occurrence_conflict"

    events = (await a.get(PREFIX + "/sync/pull")).json()["events"]
    removed, day, skipped = [event for event in events if event["seq"] == 7]
    assert [event["entity_type"] for event in (removed, day, skipped)] == ["meal", "day", "occurrence"]
    assert {event["transaction_event_count"] for event in (removed, day, skipped)} == {3}
    assert (removed["revision"], removed["payload"]) == (2, {"deleted": True})
    assert (day["revision"], day["payload"]) == (3, {"status": "partial"})
    assert (skipped["revision"], skipped["payload"]) == (2, {
        "status": "skipped", "routine_id": routine["entity_id"], "diary_date": "2026-11-22",
        "variant_id": None, "portion_factor": None, "meal_id": None,
    })
    snap = (await a.post(PREFIX + "/sync/bootstrap", json={"epoch": epoch, "bootstrap_id": str(uuid4())})).json()
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    by_kind = {document["entity_type"]: document for document in page["documents"]}
    assert by_kind["meal"]["payload"] == removed["payload"]
    assert by_kind["occurrence"]["revision"] == 2 and by_kind["occurrence"]["payload"] == skipped["payload"]
    async with AsyncSession(engine) as db:
        assert await db.scalar(select(func.count()).select_from(models.NutritionMealLine).where(
            models.NutritionMealLine.app_user_id == owner,
        )) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["replace", "delete"])
async def test_meal_mutation_rolls_back_if_resetting_day_fails(clients, monkeypatch, command):
    a, _ = clients
    epoch = await enroll(a)
    food = food_operation()
    meal = meal_operation(food)
    assert (await push(a, epoch, food, meal)).json()["receipts"][-1]["status"] == "applied"
    payload = deepcopy(meal["payload"]) if command == "replace" else None
    if payload is not None:
        payload["lines"][0]["quantity_g"] = "50"
    mutation = meal_change(meal, command, payload)

    async def reject_day(*args):
        raise RuntimeError("injected diary day write failure")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "mark_day_partial", reject_day, raising=False)
        with pytest.raises(RuntimeError, match="injected diary day write failure"):
            await push(a, epoch, mutation)

    snap = (await a.post(PREFIX + "/sync/bootstrap", json={"epoch": epoch, "bootstrap_id": str(uuid4())})).json()
    assert snap["snapshot_seq"] == 2
    page = (await a.get(PREFIX + "/sync/bootstrap/" + snap["snapshot_id"], params={"page_token": snap["page_token"]})).json()
    original, = [document for document in page["documents"] if document["entity_type"] == "meal"]
    assert original["revision"] == 1 and original["payload"]["lines"][0]["actual"]["kcal"] == "300.000"
    assert (await push(a, epoch, mutation)).json()["receipts"][0]["result_seq"] == 3


@pytest.mark.asyncio
async def test_snapshot_pages_resume_and_new_meal_in_delta(clients):
    a, _ = clients
    epoch = await enroll(a)
    foods = [food_operation() for _ in range(200)]
    for offset in range(0, 200, 50):
        batch = await push(a, epoch, *foods[offset:offset + 50])
        assert batch.status_code == 200
        assert len(batch.json()["receipts"]) == 50
    request = {"epoch": epoch, "bootstrap_id": str(uuid4())}
    snap = (await a.post(PREFIX + "/sync/bootstrap", json=request)).json()
    assert snap["snapshot_seq"] == 200
    path = PREFIX + "/sync/bootstrap/" + snap["snapshot_id"]
    first = (await a.get(path, params={"page_token": snap["page_token"]})).json()
    assert len(first["documents"]) == 200 and not first["complete"]

    meal = meal_operation(foods[0])
    assert (await push(a, epoch, meal)).json()["receipts"][0]["result_seq"] == 201
    again = (await a.post(PREFIX + "/sync/bootstrap", json=request)).json()
    assert again == snap
    final = (await a.get(path, params={"page_token": first["next_page_token"]})).json()
    assert len(final["documents"]) == 1 and final["complete"]
    delta = (await a.get(PREFIX + "/sync/pull", params={"cursor": final["resume_cursor"]})).json()
    assert [event["entity_type"] for event in delta["events"]] == ["meal", "day"]
    assert all(event["seq"] == 201 for event in delta["events"])

    assert (await a.put(PREFIX + "/onboarding/birth-date", json={
        "action": "correct", "expected_birth_date_revision": 1, "birth_date": "2020-01-01",
    })).json()["access"] == "underage"
    assert (await a.get(path, params={"page_token": first["next_page_token"]})).status_code == 403


@pytest.mark.asyncio
async def test_pending_account_deletion_blocks_writes_and_physical_delete_cascades(clients):
    a, _ = clients
    owner = (await a.get("/auth/me")).json()["id"]
    epoch = await enroll(a)
    food = food_operation()
    meal = meal_operation(food)
    dish = operation("dish", {"name": "Oats", "items": meal["payload"]["lines"]})
    assert [receipt["status"] for receipt in (await push(a, epoch, food, meal, dish)).json()["receipts"]] == ["applied"] * 3
    assert (await a.put(PREFIX + "/onboarding/manual-targets", json=manual_targets_request())).status_code == 200
    snapshot = (await a.post(PREFIX + "/sync/bootstrap", json={
        "epoch": epoch, "bootstrap_id": str(uuid4()),
    })).json()
    async with AsyncSession(engine) as db:
        await db.execute(update(AppUser).where(AppUser.id == owner).values(
            deletion_requested_at=datetime.now(timezone.utc)))
        await db.commit()
    assert (await a.get(PREFIX + "/sync/status")).status_code == 403
    assert (await push(a, epoch, food_operation())).status_code == 403
    page = PREFIX + "/sync/bootstrap/" + snapshot["snapshot_id"]
    assert (await a.get(page, params={"page_token": snapshot["page_token"]})).status_code == 403
    async with AsyncSession(engine) as db:
        await db.execute(delete(AppUser).where(AppUser.id == owner))
        for entity in (models.NutritionProfile, models.NutritionState, models.NutritionGoalRevision, models.NutritionFood,
                       models.NutritionMeal, models.NutritionMealLine, models.NutritionDay, models.NutritionSavedItem,
                       models.NutritionEvent, models.NutritionReceipt, models.NutritionSnapshot,
                       models.NutritionSnapshotPage):
            assert await db.scalar(select(func.count()).select_from(entity).where(entity.app_user_id == owner)) == 0
        await db.commit()


@pytest.mark.asyncio
async def test_guided_preview_is_read_only_and_goal_uses_confirmed_edited_targets(clients, monkeypatch):
    a, b = clients
    guided = PREFIX + "/guided"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 23, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(admission, "datetime", Clock)
    assert (await a.get(guided + "/context")).status_code == 403
    await a.put(PREFIX + "/onboarding/birth-date", json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2000-02-29",
    })
    owner = (await a.get("/auth/me")).json()["id"]
    async with AsyncSession(engine) as db:
        await db.execute(update(AppUserProfile).where(AppUserProfile.app_user_id == owner).values(gender="male"))
        db.add(UserAnthropometry(app_user_id=owner, height=180, weight=80, recorded_at=datetime(2026, 11, 20, tzinfo=timezone.utc)))
        await db.commit()
    context = (await a.get(guided + "/context")).json()
    assert (context["age"], context["sex"], context["height_cm"], context["weight_kg"]) == (26, "male", "180.000", "80.000")
    assert context["weight_date"] == "2026-11-20" and context["weight_legacy"] is True and context["goal"] is None
    inputs = {"sex": "male", "height_cm": "180", "weight_kg": "80", "activity": "moderate", "phase": "loss",
              "timezone": "Europe/Moscow", "applicability": "eligible"}
    for invalid in ({"applicability": "not_suitable"}, {"applicability": "unsure"}, {"sex": None}, {"weight_kg": "44"}):
        unavailable = await a.post(guided + "/estimate", json={**inputs, **invalid})
        assert unavailable.status_code == 200 and unavailable.json()["available"] is False
        assert "targets" not in unavailable.json()
    estimate = (await a.post(guided + "/estimate", json=inputs)).json()
    assert estimate["available"] and estimate["method"] == "mifflin_st_jeor_v1"
    assert (estimate["resting_kcal"], estimate["estimated_tdee_kcal"]) == ("1800.000", "2790.000")
    assert estimate["targets"] == {"kcal": "2651.000", "protein": "128.000", "fat": "73.600", "carb": "369.150"}
    assert estimate["program"]["weekly_rate_pct"] == "-0.250"
    female = (await a.post(guided + "/estimate", json={**inputs, "sex": "female"})).json()
    assert female["resting_kcal"] == "1634.000"
    admitted = await b.put(PREFIX + "/onboarding/birth-date", json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2008-11-23",
    })
    assert admitted.json()["access"] == "setup_required"
    assert (await b.post(guided + "/estimate", json=inputs)).json() == {
        "available": False, "reason": "outside_formula_population",
    }
    assert (await a.get(PREFIX + "/sync/status")).json()["access"] == "setup_required"
    assert (await a.put(PREFIX + "/onboarding/diary-only")).json()["mode"] == "diary_only"
    request = {**inputs, "expected_revision": 0, "effective_date": "2026-11-23", "method": estimate["method"],
               "targets": {**estimate["targets"], "protein": "130", "carb": "367.15"}, "confirmed": True}
    assert (await a.put(guided + "/targets", json={**request, "confirmed": False})).status_code == 422
    too_low = {**request, "targets": {**request["targets"], "kcal": "1000"}}
    assert (await a.put(guided + "/targets", json=too_low)).status_code == 422
    response = await a.put(guided + "/targets", json=request)
    assert response.status_code == 200
    status = response.json()
    assert status["mode"] == "guided" and status["goal"]["source"] == "guided"
    assert status["goal"]["targets"]["protein"] == "130.000"
    assert status["goal"]["program"]["safety_floor_kcal"] == "1800.000"
    assert status["goal_history"] == [status["goal"]]
    assert (await a.get(PREFIX + "/sync/status")).json() == status
    assert (await a.get(guided + "/weights")).json() == {"weights": []}
    async with AsyncSession(engine) as db:
        observations = await db.scalar(select(func.count()).select_from(UserAnthropometry).where(UserAnthropometry.app_user_id == owner))
        assert observations == 1



@pytest.mark.asyncio
async def test_shared_explicit_weight_is_dated_idempotent_and_owner_scoped(clients):
    a, b = clients
    guided = PREFIX + "/guided"
    await enroll(a)
    await enroll(b)
    request = {"client_uuid": str(uuid4()), "weight_kg": "80.25", "measured_at": "2026-11-20T22:00:00Z",
               "timezone": "Europe/Moscow"}
    future = await a.post(guided + "/weight", json={**request, "measured_at": "2099-01-01T09:00:00Z"})
    assert future.status_code == 422 and future.json()["detail"]["code"] == "weight_date_in_future"
    one, two = await asyncio.gather(a.post(guided + "/weight", json=request), a.post(guided + "/weight", json=request))
    assert one.status_code == two.status_code == 200
    observation = one.json()
    assert observation == two.json()
    assert (observation["weight_kg"], observation["diary_date"], observation["time_quality"], observation["source"]) == (
        "80.250", "2026-11-21", "measured", "nutrition",
    )
    assert (await a.post(guided + "/weight", json={**request, "weight_kg": "81"})).status_code == 409
    assert (await b.get(guided + "/weights")).json() == {"weights": []}
    eurith_body = await a.post("/body/entry", json={"height": 185, "measured_on": "2026-11-22"})
    assert eurith_body.status_code == 200
    assert [point["date"] for point in eurith_body.json()["history"]["weight"]] == ["2026-11-21"]
    assert (await a.get(guided + "/weights")).json() == {"weights": [observation]}
    assert (await a.post("/body/entry", json={"body_fat": 20, "measurements": {"waist": 85},
                                         "measured_on": "2026-11-23"})).status_code == 200
    assert [entry["date"] for entry in (await a.get("/body/entries")).json() if entry["weight"] is not None] == ["2026-11-21"]
    weight_entry = {"client_uuid": str(uuid4()), "weight": 80.25, "measured_on": "2026-11-24"}
    for _ in range(2):
        result = await a.post("/body/entry", json=weight_entry)
        assert result.status_code == 200
        assert [point["date"] for point in result.json()["history"]["weight"]] == ["2026-11-21", "2026-11-24"]
    observations = (await a.get(guided + "/weights")).json()["weights"]
    assert len(observations) == 2 and observations[-1] == observation
    assert (observations[0]["source"], observations[0]["time_quality"], observations[0]["diary_date"]) == (
        "eurith", "date_only", "2026-11-24",
    )
    owner = (await a.get("/auth/me")).json()["id"]
    async with AsyncSession(engine) as db:
        db.add(UserAnthropometry(app_user_id=owner, weight=79, height=184, submitted_fields=["weight"],
                                 measured_on=date(2026, 11, 19)))
        db.add(UserAnthropometry(app_user_id=owner, weight=78, height=185, submitted_fields=["height"],
                                 measured_on=date(2026, 11, 20)))
        await db.commit()
    dated = (await a.get(guided + "/weights")).json()["weights"]
    assert [row["diary_date"] for row in dated] == ["2026-11-24", "2026-11-21", "2026-11-19"]
    assert dated[-1]["id"] and dated[-1]["time_quality"] == "date_only"
    assert (await a.get(guided + "/weights")).json()["weights"] == dated


def recipe_operation(*items):
    return operation("dish", {"name": "Oat pudding", "items": list(items), "recipe": {
        "yield_g": "320", "serving_g": "80", "food_id": str(uuid4()),
    }})


async def apply_for_status(client, epoch, item):
    response = await push(client, epoch, item)
    assert response.status_code == 200
    return response.json()["receipts"][0]["status"]


@pytest.mark.asyncio
async def test_recipe_syncs_atomically_and_old_meals_keep_their_food_revision(clients):
    client, other = clients
    epoch, other_epoch = await enroll(client), await enroll(other)
    oats, milk = food_operation(), food_operation()
    milk["payload"].update(name="Milk", nutrients={"kcal": "25", "protein": None, "fat": "2", "carb": "5"},
                           basis={"quantity": "100", "unit": "ml"})
    oat_line = meal_operation(oats)["payload"]["lines"][0]
    milk_line = meal_operation(milk)["payload"]["lines"][0]
    del milk_line["quantity_g"]
    milk_line["quantity"] = "101.011"
    recipe = recipe_operation(oat_line, milk_line)

    result = await push(client, epoch, oats, milk, recipe)
    assert [receipt["status"] for receipt in result.json()["receipts"]] == ["applied"] * 3
    assert await apply_for_status(client, epoch, recipe) == "already_applied"
    events = (await client.get(PREFIX + "/sync/pull")).json()["events"]
    food_doc, recipe_doc = events[-2:]
    assert [(doc["entity_type"], doc["seq"], doc["transaction_event_count"]) for doc in events[-2:]] == [
        ("food", 3, 2), ("dish", 3, 2),
    ]
    food = {"entity_id": food_doc["entity_id"], "payload": food_doc["payload"]}
    assert recipe_doc["payload"]["items"][1]["actual"]["kcal"] == "25.253"
    assert recipe_doc["payload"]["recipe"] == {
        "yield_g": "320.000", "serving_g": "80.000", "food_id": recipe["payload"]["recipe"]["food_id"],
        "food": {
            "name": "Oat pudding", "nutrients": {"kcal": "325.253", "protein": None, "fat": "9.520", "carb": "42.551"},
            "basis": {"quantity": "320.000", "unit": "g"}, "source": "recipe", "recipe_id": recipe["entity_id"],
        },
    }
    assert food["payload"] == recipe_doc["payload"]["recipe"]["food"]

    old_meal = meal_operation(food)
    old_meal["payload"]["lines"][0]["quantity_g"] = "80"
    assert await apply_for_status(other, other_epoch, old_meal) == "dependency_missing"
    assert await apply_for_status(client, epoch, old_meal) == "applied"
    offline_meal = meal_operation(food)
    offline_meal["payload"]["lines"][0]["quantity_g"] = "160"

    revision = meal_change(recipe, "replace", deepcopy(recipe["payload"]))
    revision["entity_type"] = "dish"
    revision["payload"].update(name="Porridge")
    revision["payload"]["recipe"].update(yield_g="250", food_id=str(uuid4()))
    reuse_food = deepcopy(revision)
    reuse_food["payload"]["recipe"]["food_id"] = food["entity_id"]
    assert await apply_for_status(client, epoch, reuse_food) == "revision_conflict"
    assert await apply_for_status(client, epoch, revision) == "applied"
    stale = deepcopy(revision)
    stale["operation_id"] = str(uuid4())
    stale["payload"]["recipe"]["food_id"] = str(uuid4())
    assert await apply_for_status(client, epoch, stale) == "revision_conflict"
    assert await apply_for_status(client, epoch, offline_meal) == "applied"
    edit = meal_change(old_meal, "replace", deepcopy(old_meal["payload"]))
    edit["payload"]["lines"][0]["quantity_g"] = "40"
    assert await apply_for_status(client, epoch, edit) == "applied"

    snapshot = (await client.post(PREFIX + "/sync/bootstrap", json={"epoch": epoch, "bootstrap_id": str(uuid4())})).json()
    page = await client.get(PREFIX + "/sync/bootstrap/" + snapshot["snapshot_id"],
                            params={"page_token": snapshot["page_token"]})
    docs = {(doc["entity_type"], doc["entity_id"]): doc for doc in page.json()["documents"]}
    assert docs[("dish", recipe["entity_id"])]["revision"] == 2
    assert docs[("dish", recipe["entity_id"])]["payload"]["recipe"]["food"]["name"] == "Porridge"
    assert docs[("food", food["entity_id"])]["payload"] == food["payload"]
    assert ("food", stale["payload"]["recipe"]["food_id"]) not in docs
    for meal, kcal in ((old_meal, "40.657"), (offline_meal, "162.627")):
        line = docs[("meal", meal["entity_id"])]["payload"]["lines"][0]
        assert line["food"] == food["payload"]
        assert line["actual"]["kcal"] == kcal


@pytest.mark.asyncio
async def test_recipe_rejects_invalid_input_and_nested_recipe_food(clients):
    client, _ = clients
    epoch = await enroll(client)
    ingredient = food_operation()
    recipe = recipe_operation(meal_operation(ingredient)["payload"]["lines"][0])
    assert await apply_for_status(client, epoch, recipe) == "dependency_missing"
    assert await apply_for_status(client, epoch, ingredient) == "applied"

    for invalid in ({"yield_g": "0"}, {"serving_g": "0"}, {"serving_g": "321"},
                    {"yield_g": 320}, {"food_id": "invalid"}):
        candidate = deepcopy(recipe)
        candidate["payload"]["recipe"].update(invalid)
        assert await apply_for_status(client, epoch, candidate) == "validation_error"

    huge = food_operation()
    huge["payload"]["nutrients"]["kcal"] = "500000"
    assert await apply_for_status(client, epoch, huge) == "applied"
    large_line = meal_operation(huge)["payload"]["lines"][0]
    overflow = recipe_operation(large_line, {**large_line, "id": str(uuid4())})
    assert await apply_for_status(client, epoch, overflow) == "validation_error"

    assert await apply_for_status(client, epoch, recipe) == "applied"
    events = (await client.get(PREFIX + "/sync/pull")).json()["events"]
    assert [event["entity_type"] for event in events] == ["food", "food", "food", "dish"]
    food_doc = events[-2]
    assert await apply_for_status(client, epoch, operation("food", food_doc["payload"])) == "validation_error"
    assert await apply_for_status(client, epoch, operation("food", {
        **ingredient["payload"], "recipe_id": recipe["entity_id"],
    })) == "validation_error"
    line = meal_operation(food_doc)["payload"]["lines"][0]
    nested = recipe_operation(line)
    assert await apply_for_status(client, epoch, nested) == "validation_error"
    line["food"] = {key: value for key, value in line["food"].items() if key not in ("source", "recipe_id")}
    assert await apply_for_status(client, epoch, nested) == "validation_error"


@pytest.mark.asyncio
async def test_recipe_routine_confirms_grams_of_its_selected_recipe_and_clears_them_on_skip(clients):
    client, _ = clients
    epoch = await enroll(client)
    ingredient = food_operation()
    item = meal_operation(ingredient)["payload"]["lines"][0]
    recipes = [recipe_operation(item), recipe_operation(item)]
    routine = operation("routine", {"name": "Sunday dinner", "timezone": "Europe/Moscow", "category": "dinner",
                                    "days": [7], "variants": [{"id": str(uuid4()), "dish_id": recipe["entity_id"]}
                                                              for recipe in recipes]})
    routine["entity_id"] = "5ef5ee1b-1e80-4826-bb41-437fdeadbeef"
    result = await push(client, epoch, ingredient, *recipes, routine)
    assert [receipt["status"] for receipt in result.json()["receipts"]] == ["applied"] * 4
    events = (await client.get(PREFIX + "/sync/pull")).json()["events"]
    first_food, selected_food = events[1], events[3]

    revised = {**recipes[1], "operation_id": str(uuid4()), "command": "replace", "base_revision": 1,
               "payload": deepcopy(recipes[1]["payload"])}
    revised["payload"]["recipe"]["food_id"] = str(uuid4())
    assert await apply_for_status(client, epoch, revised) == "applied"

    valid = routine_occurrence(selected_food, routine)
    valid["payload"].update(portion_factor=None, recipe_portion_g="50.501")
    for invalid_fields in ({"portion_factor": "0.5"}, {"recipe_portion_g": "50"}, {"recipe_portion_g": "0"},
                           {"recipe_portion_g": None, "portion_factor": "0.5"}):
        invalid = deepcopy(valid)
        invalid["payload"].update(invalid_fields)
        assert await apply_for_status(client, epoch, invalid) == "validation_error"
    wrong_recipe = routine_occurrence(first_food, routine)
    wrong_recipe["payload"].update(portion_factor=None, recipe_portion_g="50.501")
    assert await apply_for_status(client, epoch, wrong_recipe) == "validation_error"
    several_lines = deepcopy(valid)
    line = several_lines["payload"]["meal"]["lines"][0]
    several_lines["payload"]["meal"]["lines"].append({**line, "id": str(uuid4())})
    assert await apply_for_status(client, epoch, several_lines) == "validation_error"

    assert await apply_for_status(client, epoch, valid) == "applied"
    assert await apply_for_status(client, epoch, valid) == "already_applied"
    events = (await client.get(PREFIX + "/sync/pull")).json()["events"]
    assert len(events) == 11
    meal, day, occurrence = events[-3:]
    assert [event["entity_type"] for event in (meal, day, occurrence)] == ["meal", "day", "occurrence"]
    line = meal["payload"]["lines"][0]
    assert line["food_id"] == selected_food["entity_id"]
    assert line["quantity_g"] == "50.501"
    assert line["actual"]["kcal"] == "47.345"
    assert occurrence["payload"]["recipe_portion_g"] == "50.501"
    assert occurrence["payload"]["portion_factor"] is None

    assert await apply_for_status(client, epoch, meal_change(valid, "delete")) == "applied"
    skipped = (await client.get(PREFIX + "/sync/pull")).json()["events"][-1]
    assert skipped["payload"]["status"] == "skipped"
    assert "recipe_portion_g" not in skipped["payload"]
