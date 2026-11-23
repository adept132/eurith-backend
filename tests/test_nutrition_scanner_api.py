import asyncio
from io import BytesIO
import os
from urllib.parse import urlparse
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from PIL import Image
import pytest


db_url = os.environ.get("TEST_DATABASE_URL", "")
if not db_url:
    pytest.skip("set TEST_DATABASE_URL to an isolated PostgreSQL test database", allow_module_level=True)
if (urlparse(db_url).hostname not in ("localhost", "127.0.0.1") or not urlparse(db_url).path.endswith("_test")
        or os.environ.get("DATABASE_URL") != db_url):
    raise RuntimeError("Nutrition scanner tests require a matching localhost *_test PostgreSQL database")

import firebase_admin

if not firebase_admin._apps:
    firebase_admin.initialize_app(options={"projectId": "demo-eurith-nutrition"})

from api.deps import get_current_firebase_claims
from api.nutrition.scanner import ScanResponse
from api.routers import nutrition, nutrition_scanner
from app.database import engine


PREFIX = "/nutrition/v1"


@pytest.fixture
async def clients(monkeypatch):
    monkeypatch.setenv("NUTRITION_SCAN_OPENROUTER_API_KEY", "fixture-key")
    app = FastAPI()
    app.include_router(nutrition.router)
    app.include_router(nutrition_scanner.router)

    async def claim(request: Request):
        if not (uid := request.headers.get("x-test-uid")):
            raise HTTPException(401)
        return {"uid": uid, "email": f"{uid}@example.test", "email_verified": True}

    app.dependency_overrides[get_current_firebase_claims] = claim
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, {"x-test-uid": uuid4().hex}, {"x-test-uid": uuid4().hex}
    await engine.dispose()


async def enroll(client, headers):
    response = await client.put(f"{PREFIX}/onboarding/birth-date", headers=headers, json={
        "action": "enter", "expected_birth_date_revision": 0, "birth_date": "2000-02-29",
    })
    assert response.status_code == 200
    response = await client.put(f"{PREFIX}/onboarding/diary-only", headers=headers)
    assert response.status_code == 200


def jpeg(color: str = "white") -> bytes:
    output = BytesIO()
    Image.new("RGB", (3, 2), color).save(output, "JPEG")
    return output.getvalue()


@pytest.mark.asyncio
async def test_scan_admission_replay_isolation_and_conflict(clients, monkeypatch):
    client, owner, other = clients
    url = f"{PREFIX}/label-scans/{uuid4()}/attempts/{uuid4()}"
    assert (await client.get(url)).status_code == 401
    headers = {**owner, "Content-Type": "image/jpeg"}
    assert (await client.post(url, headers=headers, content=jpeg())).status_code == 403
    await enroll(client, owner)
    await enroll(client, other)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def upstream(photo, key):
        assert key == "fixture-key"
        calls.append(photo)
        started.set()
        await release.wait()
        return ScanResponse(200, {"bases": [{"kind": "100g", "quantity": "100", "unit": "g", "energy": None,
                                             "protein": "0", "fat": None, "carb": "3"}]})

    monkeypatch.setattr(nutrition_scanner, "call_provider", upstream)
    request = asyncio.create_task(client.post(url, headers=headers, content=jpeg()))
    try:
        await asyncio.wait_for(started.wait(), 5)
        assert (await client.get(url, headers=owner)).status_code == 202
        assert (await client.get(url, headers=other)).status_code == 404
        assert (await client.post(url, headers=headers, content=jpeg())).status_code == 202
        assert (await client.post(url, headers=headers, content=jpeg("black"))).status_code == 409
    finally:
        release.set()
        finished = await request
    assert finished.status_code == 200
    assert finished.headers["Cache-Control"] == "no-store"
    assert (await client.get(url, headers=owner)).json() == finished.json()
    assert (await client.post(url, headers=headers, content=jpeg())).json() == finished.json()
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_scan_timeout_is_returned_and_saved_for_status(clients, monkeypatch):
    client, owner, _ = clients
    await enroll(client, owner)
    url = f"{PREFIX}/label-scans/{uuid4()}/attempts/{uuid4()}"

    async def timeout(*_):
        return ScanResponse(504, {"code": "GEMINI_TIMEOUT"})

    monkeypatch.setattr(nutrition_scanner, "call_provider", timeout)
    response = await client.post(url, headers={**owner, "Content-Type": "image/jpeg"}, content=jpeg())
    assert response.status_code == 504
    replay = await client.get(url, headers=owner)
    assert replay.status_code == 504
    assert replay.json() == {"code": "GEMINI_TIMEOUT"}


@pytest.mark.asyncio
async def test_identity_photo_enriches_only_the_owners_successful_attempt(clients, monkeypatch):
    client, owner, other = clients
    await enroll(client, owner)
    await enroll(client, other)
    url = f"{PREFIX}/label-scans/{uuid4()}/attempts/{uuid4()}"
    owner_photo = {**owner, "Content-Type": "image/jpeg"}
    other_photo = {**other, "Content-Type": "image/jpeg"}
    original = {"bases": [{"kind": "100g", "quantity": "100", "unit": "g", "energy": None,
                           "protein": "0", "fat": None, "carb": "3"}], "identity": {"brand": "Farm"}}

    async def read_table(*_):
        return ScanResponse(200, original)

    async def read_identity(photo, key):
        assert key == "fixture-key"
        if photo == jpeg("red"):
            return ScanResponse(200, {"identity": {"brand": "Other Farm"}})
        assert photo == jpeg("black")
        return ScanResponse(200, {"identity": {"name": "Milk 2%", "barcode": "012345678905"}})

    monkeypatch.setattr(nutrition_scanner, "call_provider", read_table)
    monkeypatch.setattr(nutrition_scanner, "call_identity_provider", read_identity, raising=False)
    assert (await client.post(f"{url}/identity", headers=owner_photo, content=jpeg("black"))).status_code == 404
    assert (await client.post(url, headers=owner_photo, content=jpeg())).json() == original
    assert (await client.post(f"{url}/identity", headers=other_photo, content=jpeg("black"))).status_code == 404
    conflict = await client.post(f"{url}/identity", headers=owner_photo, content=jpeg("red"))
    assert (conflict.status_code, conflict.json()) == (409, {"code": "IDENTITY_CONFLICT"})
    result = await client.post(f"{url}/identity", headers=owner_photo, content=jpeg("black"))
    combined = {"brand": "Farm", "name": "Milk 2%", "barcode": "012345678905"}
    assert result.status_code == 200
    assert result.json() == {"identity": combined}
    assert (await client.get(url, headers=owner)).json() == {
        "bases": original["bases"], "identity": combined,
        "identity_sources": {"brand": "nutrition_photo", "name": "identity_photo", "barcode": "identity_photo"},
    }


@pytest.mark.asyncio
async def test_concurrent_identity_photos_preserve_both_additions_and_original_bases(clients, monkeypatch):
    client, owner, _ = clients
    await enroll(client, owner)
    url = f"{PREFIX}/label-scans/{uuid4()}/attempts/{uuid4()}"
    headers = {**owner, "Content-Type": "image/jpeg"}
    bases = [{"kind": "100g", "quantity": "100", "unit": "g", "energy": None,
              "protein": "0", "fat": None, "carb": "3"}]
    arrived = set()
    both_reading = asyncio.Event()

    async def read_table(*_):
        return ScanResponse(200, {"bases": bases})

    async def read_identity(photo, _):
        arrived.add(photo)
        if len(arrived) == 2:
            both_reading.set()
        await asyncio.wait_for(both_reading.wait(), 5)
        details = {"brand": "Farm"} if photo == jpeg("black") else {"name": "Milk 2%"}
        return ScanResponse(200, {"identity": details})

    monkeypatch.setattr(nutrition_scanner, "call_provider", read_table)
    monkeypatch.setattr(nutrition_scanner, "call_identity_provider", read_identity)
    assert (await client.post(url, headers=headers, content=jpeg())).status_code == 200
    replies = await asyncio.gather(*(client.post(f"{url}/identity", headers=headers, content=jpeg(color))
                                     for color in ("black", "red")))
    assert [reply.status_code for reply in replies] == [200, 200]
    assert (await client.get(url, headers=owner)).json() == {
        "bases": bases, "identity": {"brand": "Farm", "name": "Milk 2%"},
        "identity_sources": {"brand": "identity_photo", "name": "identity_photo"},
    }
