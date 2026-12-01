import asyncio
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlparse
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1")
        or not urlparse(db_url).path.endswith("_test") or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Physical goal tests require a matching localhost *_test PostgreSQL database")

import firebase_admin
from fastapi import HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.main import app
from api.services.account_service import purge_user
from api.services.models import AppUser, SharedPhysicalGoal, UserGoal
from app.database import SessionLocal, engine


PREFIX = "/nutrition/v1"
SHARED = "/account/physical-goal"
STATUS = PREFIX + "/sync/status"
LINK = PREFIX + "/physical-goal/link"
KEEP = PREFIX + "/physical-goal/keep"
MANUAL = PREFIX + "/onboarding/manual-targets"
GUIDED = PREFIX + "/guided"
TARGETS = {"kcal": "2000", "protein": "110", "fat": "65", "carb": "240"}
BASE = {"expected_revision": 0, "effective_date": "2026-11-22", "targets": TARGETS}


@pytest.fixture
async def clients(monkeypatch):
    monkeypatch.setenv("NUTRITION_CURSOR_SECRET", "test-only-cursor-secret-that-is-long-enough")

    async def claims(request: Request):
        uid = request.headers.get("x-test-uid")
        if not uid:
            raise HTTPException(401)
        return {"uid": uid, "email": f"{uid}@example.test", "email_verified": True}

    monkeypatch.setitem(app.dependency_overrides, get_current_firebase_claims, claims)
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-uid": uuid4().hex}) as a,
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"x-test-uid": uuid4().hex}) as b,
    ):
        yield a, b
    await engine.dispose()


def body(title, revision):
    return {"title": title, "expected_revision": revision}


def error(response, status_code, code):
    assert response.status_code == status_code, response.text
    assert response.json()["detail"]["code"] == code


async def enroll(client, *, numerical=True):
    response = await client.put(PREFIX + "/onboarding/birth-date", json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "1995-03-05",
    })
    assert response.json()["access"] == "setup_required"
    response = await client.put(MANUAL, json=BASE) if numerical else await client.put(PREFIX + "/onboarding/diary-only")
    assert response.status_code == 200, response.text
    return {"X-Nutrition-Epoch": response.json()["epoch"]}


async def linked_target(client):
    headers = await enroll(client)
    assert (await client.put(SHARED, json=body("Бег на 10 км", 0))).status_code == 200
    linked = await client.put(LINK, json={"linked": True, "expected_revision": 1}, headers=headers)
    assert linked.status_code == 200, linked.text
    return headers, linked.json()


async def test_shared_goal_requires_authentication(clients):
    a, _ = clients
    assert (await a.get(SHARED, headers={"x-test-uid": ""})).status_code == 401


async def test_shared_goal_is_optional_account_owned_and_versioned(clients):
    a, b = clients
    empty = {"title": None, "revision": 0}
    assert (await a.get(SHARED)).json() == empty
    assert (await a.put(SHARED, json=body(None, 0))).json() == empty
    for invalid in ("   ", "я" * 121, "bad\u0000title"):
        assert (await a.put(SHARED, json=body(invalid, 0))).status_code == 422
    first = {"title": "Бег на 10 км", "revision": 1}
    assert (await a.put(SHARED, json=body("  Бег на 10 км  ", 0))).json() == first
    assert (await a.put(SHARED, json=body(first["title"], 1))).json() == first
    assert (await b.get(SHARED)).json() == empty
    error(await a.put(SHARED, json=body("Прерванное редактирование", 0)), 409, "physical_goal_revision_conflict")
    assert "physical_goal" not in (await a.get(STATUS)).json()

    # Two editors submit different updates based on the same revision.
    responses = await asyncio.gather(*(a.put(SHARED, json=body(title, 1)) for title in ("Title A", "Title B")))
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(response for response in responses if response.status_code == 200)
    assert (await a.get(SHARED)).json() == winner.json()
    assert winner.json()["revision"] == 2


async def test_change_and_keep_preserve_numerical_targets_meals_and_concrete_eurith_goal(clients):
    a, _ = clients
    headers, linked = await linked_target(a)
    assert linked["physical_goal"] == {"title": "Бег на 10 км", "revision": 1, "linked": True, "review_required": False}
    async with SessionLocal.begin() as db:
        owner = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == a.headers["x-test-uid"]))
        db.add(UserGoal(app_user_id=owner, goal_type="bodyweight", target_value=72))

    food_id, meal_id = str(uuid4()), str(uuid4())
    food = {"name": "Oats", "nutrients": {"kcal": "200", "protein": "10", "fat": "5", "carb": "25"}}
    meal = {"diary_date": "2026-11-22", "occurred_at": "2026-11-22T08:00:00Z", "timezone": "UTC",
            "category": "breakfast", "lines": [{"id": str(uuid4()), "food_id": food_id, "food": food,
                                               "food_revision": 1, "quantity_g": "150"}]}
    operations = [{"entity_type": kind, "entity_id": row_id, "operation_id": str(uuid4()), "command": "create",
                   "schema_version": 1, "base_revision": 0, "payload": payload}
                  for kind, row_id, payload in (("food", food_id, food), ("meal", meal_id, meal))]
    pushed = await a.post(PREFIX + "/sync/push", json={"protocol_version": 1, "epoch": headers["X-Nutrition-Epoch"],
                                                      "operations": operations})
    assert [row["status"] for row in pushed.json()["receipts"]] == ["applied", "applied"]
    before = (await a.get(STATUS)).json()

    assert (await a.put(SHARED, json=body("Бег на 21 км", 1))).status_code == 200
    pending = {"title": "Бег на 21 км", "revision": 2, "linked": True, "review_required": True}
    assert (await a.get(STATUS)).json() == {**before, "physical_goal": pending}
    assert (await a.put(LINK, json={"linked": True, "expected_revision": 2}, headers=headers)).json()["physical_goal"] == pending
    error(await a.put(KEEP, json={"expected_revision": 1}, headers=headers), 409, "physical_goal_revision_conflict")
    kept = await a.put(KEEP, json={"expected_revision": 2}, headers=headers)
    assert kept.json() == {**before, "physical_goal": {**pending, "review_required": False}}

    assert (await a.put(SHARED, json=body(None, 2))).json() == {"title": None, "revision": 3}
    ended = {"title": None, "revision": 3, "linked": False, "review_required": False}
    assert (await a.get(STATUS)).json() == {**before, "physical_goal": ended}
    assert (await a.put(SHARED, json=body("Поддерживать форму", 3))).status_code == 200
    assert (await a.get(STATUS)).json()["physical_goal"] == {**ended, "title": "Поддерживать форму", "revision": 4}
    data = (await a.get(PREFIX + "/export")).json()
    assert [row["entity_id"] for row in data["documents"] if row["entity_type"] == "meal"] == [meal_id]
    async with SessionLocal() as db:
        concrete = await db.scalar(select(UserGoal).where(UserGoal.app_user_id == owner))
        assert concrete.goal_type == "bodyweight" and concrete.target_value == 72


async def test_admission_epoch_and_reset_are_enforced(clients):
    a, b = clients
    headers = await enroll(a, numerical=False)
    assert (await a.put(SHARED, json=body("Keep fit", 0))).status_code == 200
    command = {"linked": True, "expected_revision": 1}
    error(await a.put(LINK, json=command), 409, "epoch_mismatch")
    error(await a.put(LINK, json=command, headers=headers), 409, "physical_goal_link_unavailable")
    assert (await a.put(MANUAL, json=BASE, headers=headers)).status_code == 200
    assert (await a.put(LINK, json=command, headers=headers)).json()["physical_goal"]["linked"]

    changed = await a.put(PREFIX + "/onboarding/birth-date", json={
        "action": "correct", "expected_birth_date_revision": 1,
        "birth_date": (datetime.now(timezone.utc).date() - timedelta(days=365 * 12)).isoformat(),
    })
    assert changed.json()["access"] == "underage" and "physical_goal" not in changed.json()
    error(await a.put(KEEP, json={"expected_revision": 1}, headers=headers), 403, "underage")
    assert (await a.get(SHARED)).json() == {"title": "Keep fit", "revision": 1}
    assert (await a.put(PREFIX + "/onboarding/birth-date", json={
        "action": "correct", "expected_birth_date_revision": 2, "birth_date": "1995-03-05",
    })).json()["access"] == "ready"

    reset = await a.post(PREFIX + "/data/reset", json={"expected_epoch": headers["X-Nutrition-Epoch"],
                        "operation_id": str(uuid4()), "confirmed": True})
    assert reset.status_code == 200, reset.text
    new_headers = {"X-Nutrition-Epoch": reset.json()["epoch"]}
    error(await a.put(LINK, json=command, headers=headers), 409, "epoch_mismatch")
    assert (await a.get(SHARED)).json() == {"title": "Keep fit", "revision": 1}
    assert (await a.put(MANUAL, json=BASE, headers=new_headers)).json()["physical_goal"] == {
        "title": "Keep fit", "revision": 1, "linked": False, "review_required": False,
    }
    assert (await b.get(SHARED)).json() == {"title": None, "revision": 0}


async def test_concurrent_keep_leaves_a_newer_goal_pending(clients):
    a, _ = clients
    headers, before = await linked_target(a)
    assert (await a.put(SHARED, json=body("First change", 1))).status_code == 200
    kept, changed = await asyncio.gather(
        a.put(KEEP, json={"expected_revision": 2}, headers=headers),
        a.put(SHARED, json=body("Second change", 2)),
    )
    assert changed.status_code == 200, changed.text
    if kept.status_code != 200:
        error(kept, 409, "physical_goal_revision_conflict")
    assert (await a.get(STATUS)).json() == {
        **before, "physical_goal": {"title": "Second change", "revision": 3, "linked": True, "review_required": True},
    }


async def test_pending_deletion_blocks_shared_goal_and_purge_removes_it(clients):
    a, _ = clients
    await linked_target(a)
    assert (await a.post("/account/deletion")).status_code == 200
    assert (await a.get(SHARED)).status_code == 403
    assert (await a.put(SHARED, json=body(None, 1))).status_code == 403
    async with SessionLocal() as db:
        owner = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == a.headers["x-test-uid"]))
        assert await db.get(SharedPhysicalGoal, owner) is not None
        await purge_user(db, owner)
    async with SessionLocal() as db:
        assert await db.get(SharedPhysicalGoal, owner) is None


@pytest.mark.parametrize("guided", [False, True])
async def test_review_confirmation_is_atomic_and_preserves_revisions(clients, guided):
    a, _ = clients
    headers, initial = await linked_target(a)
    zone = "Pacific/Kiritimati"
    today = datetime.now(ZoneInfo(zone)).date()
    scheduled = (today + timedelta(days=3)).isoformat()
    normal_change = {**BASE, "expected_revision": 1, "effective_date": scheduled}
    assert (await a.put(SHARED, json=body("Build strength", 1))).status_code == 200
    assert (await a.put(MANUAL, json=normal_change, headers=headers)).status_code == 200
    before = (await a.put(MANUAL, json={**normal_change, "expected_revision": 2,
                          "effective_date": (today + timedelta(days=1)).isoformat()}, headers=headers)).json()
    assert before["physical_goal"]["review_required"]
    assert before["goal_history"][0] == initial["goal"]

    review = {**BASE, "expected_revision": 3, "effective_date": scheduled, "physical_goal_revision": 2,
              "targets": {**TARGETS, "kcal": "2080"}, "timezone": zone}
    path = MANUAL
    if guided:
        path = GUIDED + "/targets"
        inputs = {"sex": "male", "height_cm": "178", "weight_kg": "77", "activity": "moderate",
                  "phase": "gain", "timezone": zone, "applicability": "eligible"}
        estimate = (await a.post(GUIDED + "/estimate", json=inputs)).json()
        review.update(inputs, targets=estimate["targets"], method=estimate["method"], confirmed=True)

    error(await a.put(path, json={**review, "physical_goal_revision": 1}, headers=headers),
          409, "physical_goal_revision_conflict")
    error(await a.put(path, json={**review, "expected_revision": 1}, headers=headers), 409, "goal_revision_conflict")
    error(await a.put(path, json={**review, "effective_date": (today + timedelta(days=1)).isoformat()}, headers=headers),
          422, "physical_goal_effective_date_invalid")
    assert (await a.get(STATUS)).json() == before

    saved = await a.put(path, json=review, headers=headers)
    assert saved.status_code == 200, saved.text
    updated = saved.json()
    assert [row["revision"] for row in updated["goal_history"] if row["revision"] >= 2] == [3, 2, 4]
    assert updated["goal_history"][0] == initial["goal"]
    assert {key: Decimal(value) for key, value in updated["goal"]["targets"].items()} == {
        key: Decimal(value) for key, value in review["targets"].items()
    }
    assert updated["goal"]["effective_date"] == scheduled
    assert not updated["physical_goal"]["review_required"]
    error(await a.put(path, json=review, headers=headers), 409, "physical_goal_review_required")


async def test_review_cannot_change_the_current_local_day(clients):
    a, _ = clients
    headers, initial = await linked_target(a)
    assert (await a.put(SHARED, json=body("Build strength", 1))).status_code == 200
    zone = "Pacific/Kiritimati"
    today = datetime.now(ZoneInfo(zone)).date()
    review = {**BASE, "expected_revision": 1, "effective_date": today.isoformat(), "timezone": zone,
              "physical_goal_revision": 2}
    error(await a.put(MANUAL, json=review, headers=headers), 422, "physical_goal_effective_date_invalid")
    assert (await a.put(MANUAL, json={**review, "timezone": "Not/AZone"}, headers=headers)).status_code == 422
    assert (await a.get(STATUS)).json()["goal"] == initial["goal"]
