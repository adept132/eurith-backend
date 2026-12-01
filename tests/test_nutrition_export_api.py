from datetime import date, datetime, timezone
from decimal import Decimal
import os
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import HTTPException, Request
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select, update


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1")
        or not urlparse(db_url).path.endswith("_test") or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Nutrition export tests require a matching localhost *_test PostgreSQL database")

import firebase_admin

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.main import app
from api.nutrition.adjustment_models import NutritionAdjustmentDecision
from api.nutrition.models import NutritionSavedItem
from api.services.models import AppUser, UserAnthropometry
from app.database import SessionLocal, engine


PREFIX = "/nutrition/v1"
EXPORT = PREFIX + "/export"


@pytest.fixture
async def client(monkeypatch):
    async def claims(request: Request):
        uid = request.headers.get("x-test-uid")
        if uid is None:
            raise HTTPException(401)
        return {"uid": uid, "email": f"{uid}@example.test", "email_verified": True}

    monkeypatch.setitem(app.dependency_overrides, get_current_firebase_claims, claims)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await engine.dispose()


async def enroll(client, headers, birth_date="2000-02-29"):
    confirmed = await client.put(PREFIX + "/onboarding/birth-date", headers=headers, json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": birth_date,
    })
    assert confirmed.status_code == 200
    if confirmed.json()["access"] != "underage":
        ready = await client.put(PREFIX + "/onboarding/diary-only", headers=headers)
        assert ready.status_code == 200
        return ready.json()["epoch"]


def operation(kind, payload):
    return {"operation_id": str(uuid4()), "entity_id": str(uuid4()), "entity_type": kind,
            "command": "create", "schema_version": 1, "base_revision": 0, "payload": payload}


async def seed_diary(client, headers, epoch, name):
    food = operation("food", {"name": name, "nutrients": {
        "kcal": "200", "protein": None, "fat": "5", "carb": "25",
    }})
    meal = operation("meal", {
        "diary_date": "2024-01-03", "occurred_at": "2024-01-03T15:00:00Z", "timezone": "Europe/Moscow",
        "category": "dinner", "lines": [{"id": str(uuid4()), "food_id": food["entity_id"],
                                         "food_revision": 1, "quantity_g": "150", "food": food["payload"]}],
    })
    removed = {**meal, "entity_id": str(uuid4())}
    removed["operation_id"] = str(uuid4())
    delete_meal = {**removed, "operation_id": str(uuid4()), "base_revision": 1, "command": "delete", "payload": {}}
    response = await client.post(PREFIX + "/sync/push", headers=headers, json={
        "protocol_version": 1, "epoch": epoch, "operations": [food, meal, removed, delete_meal],
    })
    assert response.status_code == 200
    assert [receipt["status"] for receipt in response.json()["receipts"]] == ["applied"] * 4
    return removed["entity_id"]


async def set_goal(client, headers, expected_revision, effective_date, kcal):
    result = await client.put(PREFIX + "/onboarding/manual-targets", headers=headers, json={
        "expected_revision": expected_revision, "effective_date": effective_date,
        "targets": {"kcal": kcal, "protein": "150", "fat": "70", "carb": "242.5"},
    })
    assert result.status_code == 200, result.text
    return result.json()["goal"]["id"]


@pytest.mark.asyncio
async def test_export_preserves_owned_diary_and_full_nutrition_history(client):
    owner_uid, other_uid = uuid4().hex, uuid4().hex
    own, other = {"x-test-uid": owner_uid}, {"x-test-uid": other_uid}
    own_epoch, other_epoch = await enroll(client, own), await enroll(client, other)
    removed_id = await seed_diary(client, own, own_epoch, "Овсянка")
    await seed_diary(client, other, other_epoch, "Other diary")
    first_goal = await set_goal(client, own, 0, "2022-01-01", "2200.125")
    second_goal = await set_goal(client, own, 1, "2023-01-01", "2100.25")
    third_goal = await set_goal(client, own, 2, "2024-01-01", "2000.5")
    other_goal = await set_goal(client, other, 0, "2022-01-01", "2500")

    now = datetime.now(timezone.utc)
    items = {kind: str(uuid4()) for kind in ("dish", "routine", "occurrence")}
    async with SessionLocal() as db:
        owner = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == owner_uid))
        other_id = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == other_uid))
        db.add_all([NutritionSavedItem(app_user_id=owner, id=entity_id, kind=kind, payload={"name": kind})
                    for kind, entity_id in items.items()])
        decisions = [(owner, own_epoch, False), (other_id, other_epoch, True), (owner, uuid4(), True)]
        for decision_owner, epoch, accepted in decisions:
            db.add(NutritionAdjustmentDecision(app_user_id=decision_owner, epoch=epoch, proposal_id=uuid4().hex,
                                               kind="adaptive", goal_revision=1, scope_date=date(2024, 1, 2),
                                               accepted=accepted, decided_at=now, proposal={"goal_revision": 1},
                                               evidence={"rules_version": "test-v1", "weights": ["private evidence"]}))
        db.add(UserAnthropometry(app_user_id=owner, weight=Decimal("84.125"), recorded_at=now,
                                 explicit_weight=True, observation_id=uuid4(), source_app="nutrition"))
        await db.commit()

    result = await client.get(EXPORT, headers=own, params={"app_user_id": other_id})
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    data = result.json()
    assert set(data) == {"schema_version", "exported_at", "documents", "goal_history"}
    assert data["schema_version"] == 1
    assert datetime.fromisoformat(data["exported_at"]).utcoffset().total_seconds() == 0
    documents = {doc["entity_type"]: doc for doc in data["documents"]}
    assert len(documents) == len(data["documents"]) == 8
    assert documents["food"]["payload"]["name"] == "Овсянка"
    assert documents["meal"]["payload"]["lines"][0]["actual"]["kcal"] == "300.000"
    assert documents["meal"]["payload"]["lines"][0]["actual"]["protein"] is None
    assert documents["day"]["payload"] == {"status": "partial"}
    assert documents["profile"]["payload"] == {"mode": "manual", "active_goal_plan_id": third_goal}
    for kind, entity_id in items.items():
        assert documents[kind]["entity_id"] == entity_id
    assert documents["adjustment"]["payload"]["accepted"] is False
    assert documents["adjustment"]["payload"]["rules_version"] == "test-v1"
    assert [goal["id"] for goal in data["goal_history"]] == [first_goal, second_goal, third_goal]
    assert [goal["effective_date"] for goal in data["goal_history"]] == ["2022-01-01", "2023-01-01", "2024-01-01"]
    assert data["goal_history"][0]["targets"]["kcal"] == "2200.125"
    for excluded in ("Other diary", other_goal, removed_id, "2000-02-29", "private evidence", "84.125",
                     owner_uid, other_uid):
        assert excluded not in result.text


@pytest.mark.asyncio
async def test_export_requires_account_and_nutrition_access_but_no_goal(client):
    assert (await client.get(EXPORT)).status_code == 401
    headers = {"x-test-uid": uuid4().hex}
    assert (await client.get(EXPORT, headers=headers)).json()["detail"]["code"] == "birth_date_required"
    await enroll(client, headers, birth_date="2020-01-01")
    blocked = await client.get(EXPORT, headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["detail"]["code"] == "underage"

    adult = {"x-test-uid": uuid4().hex}
    await enroll(client, adult)
    empty = await client.get(EXPORT, headers=adult)
    assert empty.status_code == 200
    assert empty.json()["goal_history"] == []
    assert [doc["entity_type"] for doc in empty.json()["documents"]] == ["profile"]


@pytest.mark.asyncio
async def test_export_is_unavailable_when_account_deletion_is_pending(client):
    uid = uuid4().hex
    headers = {"x-test-uid": uid}
    await enroll(client, headers)
    async with SessionLocal() as db:
        await db.execute(update(AppUser).where(AppUser.firebase_uid == uid).values(
            deletion_requested_at=datetime.now(timezone.utc),
        ))
        await db.commit()
    result = await client.get(EXPORT, headers=headers)
    assert result.status_code == 403
    assert result.json()["detail"]["error"] == "account_pending_deletion"
