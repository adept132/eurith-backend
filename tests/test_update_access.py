from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

OWNER_UID = "hrwxtskkXEXHmAvc0p6aiV0Iqm63"


def user(uid=OWNER_UID, **extra):
    return SimpleNamespace(firebase_uid=uid, is_active=True, deletion_requested_at=None, **extra)


def test_only_owner_uid_is_allowed_by_default(monkeypatch):
    from api.services.update_access import preview_allowed

    monkeypatch.delenv("PREVIEW_UPDATES_ALLOWED_UIDS", raising=False)
    assert preview_allowed(user()) is True
    assert preview_allowed(user("someone-else", email="botsman.d132@gmail.com")) is False
    assert preview_allowed(user("")) is False


def test_allowlist_can_be_replaced_and_revoked(monkeypatch):
    from api.services.update_access import preview_allowed

    monkeypatch.setenv("PREVIEW_UPDATES_ALLOWED_UIDS", " other-uid, third-uid, ")
    assert preview_allowed(user()) is False
    assert preview_allowed(user("other-uid")) is True
    assert preview_allowed(user("third-uid")) is True
    monkeypatch.setenv("PREVIEW_UPDATES_ALLOWED_UIDS", "")
    assert preview_allowed(user()) is False


@pytest.mark.parametrize("field,value", [("is_active", False), ("deletion_requested_at", datetime.now(timezone.utc))])
def test_inactive_or_deleted_account_cannot_get_preview(monkeypatch, field, value):
    from api.services.update_access import preview_allowed

    monkeypatch.delenv("PREVIEW_UPDATES_ALLOWED_UIDS", raising=False)
    account = user()
    setattr(account, field, value)
    assert preview_allowed(account) is False


def app_with_router():
    from api.routers.updates import router

    app = FastAPI()
    app.include_router(router)
    return app


def test_access_response_is_personal_and_not_cacheable(monkeypatch):
    from api.services.app_user_service import get_current_app_user

    monkeypatch.delenv("PREVIEW_UPDATES_ALLOWED_UIDS", raising=False)
    app = app_with_router()
    app.dependency_overrides[get_current_app_user] = lambda: user()
    with TestClient(app) as client:
        response = client.get("/updates/access?uid=someone-else")
    assert response.status_code == 200
    assert response.json() == {"account_uid": OWNER_UID, "allowed": True, "preview_channel": "preview"}
    assert response.headers["cache-control"] == "no-store"


def test_query_cannot_grant_access_to_another_account():
    from api.services.app_user_service import get_current_app_user

    app = app_with_router()
    app.dependency_overrides[get_current_app_user] = lambda: user("someone-else")
    with TestClient(app) as client:
        response = client.get("/updates/access?uid=" + OWNER_UID)
    assert response.json()["allowed"] is False
    assert response.json()["account_uid"] == "someone-else"


def test_missing_or_invalid_firebase_credentials_cannot_get_access(monkeypatch):
    def invalid_token(_token):
        raise ValueError("invalid")

    monkeypatch.setattr("api.deps.verify_firebase_token", invalid_token)
    app = app_with_router()
    with TestClient(app) as client:
        assert client.get("/updates/access").status_code in (401, 403)
        response = client.get("/updates/access", headers={"Authorization": "Bearer invalid"})
        assert response.status_code == 401
