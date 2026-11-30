import asyncio
import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from test_nutrition_api import PREFIX, enroll, food_operation, meal_operation, push

from api.routers.account import router as account_router
from api.routers.auth import router as auth_router
from api.routers.nutrition import router as nutrition_router
from api.services.account_service import DELETION_GRACE_PERIOD, purge_expired
from api.services.models import AppUser
from app.database import SessionLocal, engine

import firebase_admin
from firebase_admin import auth, exceptions
from fastapi import FastAPI


auth_host = os.environ.get("FIREBASE_AUTH_EMULATOR_HOST", "")
if auth_host.split(":")[0] not in ("localhost", "127.0.0.1"):
    pytest.skip("requires a loopback Firebase Auth emulator", allow_module_level=True)
if firebase_admin.get_app().project_id != "demo-eurith-nutrition":
    raise RuntimeError("shared account tests require the demo Firebase project")


@pytest.fixture
async def account():
    app = FastAPI()
    app.include_router(account_router)
    app.include_router(auth_router)
    app.include_router(nutrition_router)
    email = f"account-{uuid4().hex}@example.test"
    password = uuid4().hex
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api,
        AsyncClient(base_url=f"http://{auth_host}") as firebase,
    ):
        signed_up = await firebase.post("/identitytoolkit.googleapis.com/v1/accounts:signUp?key=demo",
                                       json={"email": email, "password": password, "returnSecureToken": True})
        assert signed_up.status_code == 200
        identity = signed_up.json()
        uid = identity["localId"]
        try:
            yield api, firebase, identity, email, password
        finally:
            try:
                auth.delete_user(uid)
            except auth.UserNotFoundError:
                pass
            async with SessionLocal() as db:
                user = await db.scalar(select(AppUser).where(AppUser.firebase_uid == uid))
                if user is not None:
                    await db.delete(user)
                    await db.commit()
            await engine.dispose()


async def sign_in(firebase, email, password):
    response = await firebase.post("/identitytoolkit.googleapis.com/v1/accounts:signInWithPassword?key=demo",
                                   json={"email": email, "password": password, "returnSecureToken": True})
    assert response.status_code == 200
    return response.json()


def bearer(identity):
    return {"Authorization": f"Bearer {identity['idToken']}"}


async def test_global_signout_revokes_both_tokens_preserves_nutrition(account):
    api, firebase, first, email, password = account
    second = await sign_in(firebase, email, password)
    api.headers.update(bearer(first))
    epoch = await enroll(api)
    food = food_operation()
    meal = meal_operation(food)
    assert (await push(api, epoch, food, meal)).json()["receipts"][-1]["result_seq"] == 2
    assert (await api.get("/auth/me", headers=bearer(second))).status_code == 200

    assert (await api.post("/account/sessions/revoke")).status_code == 204
    for identity in (first, second):
        for path in ("/auth/me", PREFIX + "/sync/status"):
            response = await api.get(path, headers=bearer(identity))
            assert response.status_code == 401
            assert response.json()["detail"]["code"] == "session_revoked"
    # A fresh sign-in is measured in whole seconds by the identity provider.
    await asyncio.sleep(1.1)
    fresh = await sign_in(firebase, email, password)
    response = await api.get(PREFIX + "/sync/status", headers=bearer(fresh))
    assert response.status_code == 200
    assert response.json()["epoch"] == epoch
    assert response.json()["current_seq"] == 2


async def test_purge_blocks_old_queue_and_does_not_recreate_deleted_user(account, monkeypatch):
    api, _, identity, _, _ = account
    api.headers.update(bearer(identity))
    epoch = await enroll(api)
    food = food_operation()
    meal = meal_operation(food)
    assert (await push(api, epoch, food, meal)).json()["receipts"][-1]["result_seq"] == 2
    old_queue = food_operation()

    status = await api.post("/account/deletion")
    assert status.status_code == 200
    assert status.json()["purge_at"]
    assert (await push(api, epoch, old_queue)).status_code == 403
    cancelled = await api.delete("/account/deletion")
    assert cancelled.status_code == 200
    assert cancelled.json()["purge_at"] is None
    assert (await api.get(PREFIX + "/sync/status")).json()["current_seq"] == 2
    assert (await api.post("/account/deletion")).status_code == 200

    def unavailable(_uid):
        raise exceptions.UnavailableError("simulated outage")

    due = datetime.now(timezone.utc) + DELETION_GRACE_PERIOD + timedelta(seconds=1)
    async with SessionLocal() as db:
        app_user_id = await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == identity["localId"]))
        with monkeypatch.context() as patch:
            patch.setattr(auth, "delete_user", unavailable)
            assert app_user_id not in await purge_expired(db, now=due)
        assert (await api.get("/account")).json()["purge_at"]
        assert app_user_id in await purge_expired(db, now=due)

    for response in (await push(api, epoch, old_queue), await api.get("/auth/me"), await api.get("/account")):
        assert response.status_code == 401
        assert response.json()["detail"]["code"] == "account_deleted"
    async with SessionLocal() as db:
        assert await db.get(AppUser, app_user_id) is None
        assert await db.scalar(select(AppUser.id).where(AppUser.firebase_uid == identity["localId"])) is None


async def test_running_server_purges_due_accounts_without_restart(monkeypatch):
    from api import main

    stop = asyncio.Event()
    cycles = []

    async def purge():
        cycles.append("purged")
        if len(cycles) == 2:
            stop.set()

    monkeypatch.setattr(main, "_purge_expired_accounts", purge)
    await asyncio.wait_for(main._account_purge_worker(stop, interval_seconds=0.01), timeout=2)
    assert cycles == ["purged", "purged"]
