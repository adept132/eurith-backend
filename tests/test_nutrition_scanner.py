import asyncio
from io import BytesIO
import json

import httpx
from PIL import Image
import pytest

from api.nutrition import scanner
from api.nutrition.scanner import ScanResponse, read_jpeg, recognize


@pytest.fixture
def jpeg():
    image = BytesIO()
    Image.new('RGB', (3, 2)).save(image, 'JPEG')
    return image.getvalue()


def model_output(fields):
    return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps(fields),
    }}]})


@pytest.mark.asyncio
async def test_request_and_response_preserve_bases_units_and_unknowns(jpeg):
    def provider(request):
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer fixture-key"
        assert body["model"] == "google/gemini-3.5-flash-lite"
        assert body["reasoning"] == {"effort": "minimal", "exclude": True}
        image = body["messages"][0]["content"][1]["image_url"]["url"]
        import base64
        assert base64.b64decode(image.removeprefix("data:image/jpeg;base64,")) == jpeg
        return model_output({
            "100ml": {"kj": "48.0", "fat": 0, "protein": "<0.5"},
            "serving": {"serving_quantity": "33.5", "serving_unit": "ml", "kcal": 4.5, "carb": 1},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        assert await recognize(jpeg, client, "fixture-key") == ScanResponse(200, {"bases": [
            {"kind": "100ml", "quantity": "100", "unit": "ml", "energy": {"value": "48.0", "unit": "kJ"},
             "protein": "<0.5", "fat": "0", "carb": None},
            {"kind": "serving", "quantity": "33.5", "unit": "ml", "energy": {"value": "4.5", "unit": "kcal"},
             "protein": None, "fat": None, "carb": "1"},
        ]})


@pytest.mark.asyncio
async def test_original_photo_returns_identity_alongside_nutrients(jpeg):
    values = model_output({
        "100g": {"kcal": "42 ккал", "protein": "4г"},
        "identity": {"name": "  Milk 2%  ", "brand": None, "barcode": "012345678905"},
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: values)) as client:
        assert await recognize(jpeg, client, "fixture-key") == ScanResponse(200, {
            "bases": [{"kind": "100g", "quantity": "100", "unit": "g", "energy": {"value": "42", "unit": "kcal"},
                       "protein": "4", "fat": None, "carb": None}],
            "identity": {"name": "Milk 2%", "barcode": "012345678905"},
            "identity_sources": {"name": "nutrition_photo", "barcode": "nutrition_photo"},
        })


@pytest.mark.asyncio
async def test_nutrition_object_preserves_label_bases(jpeg):
    values = model_output({
        "nutrition": {"100g": {"kcal": "329", "protein": "7,2", "fat": "8,5", "carb": "56"}},
        "identity": {"name": "Test product"},
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: values)) as client:
        result = await recognize(jpeg, client, "fixture-key")
    assert result.body["bases"] == [
        {"kind": "100g", "quantity": "100", "unit": "g", "energy": {"value": "329", "unit": "kcal"},
         "protein": "7.2", "fat": "8.5", "carb": "56"},
    ]
    assert result.body["identity"] == {"name": "Test product"}


@pytest.mark.asyncio
async def test_diagnostic_compares_raw_and_parsed_values_only_for_armed_owner(jpeg, tmp_path, monkeypatch, caplog):
    marker = tmp_path / "probe.json"
    marker.write_text(json.dumps({"user_id": 44, "expires_at": 1100}))
    monkeypatch.setattr(scanner, "SCAN_PROBE_FILE", marker)
    monkeypatch.setattr(scanner, "time", lambda: 1000)
    values = model_output({
        "100g": {"kcal": "360 ккал", "protein": "6г", "fat": "4,5 г", "carb": "74 мг"},
        "identity": {"name": "UNLOGGED PRODUCT"},
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: values)) as client:
        result = await recognize(jpeg, client, "fixture-key")
    with caplog.at_level("INFO", logger="uvicorn.error"):
        scanner.log_scan_probe(45, "skipped", "other", result)
        scanner.log_scan_probe(44, "selected", "current", result)
        monkeypatch.setattr(scanner, "time", lambda: 1200)
        scanner.log_scan_probe(44, "expired", "past", result)
    line, = [record.getMessage() for record in caplog.records if record.getMessage().startswith("NUTRITION_SCAN_PROBE ")]
    event = json.loads(line.split(" ", 1)[1])
    assert event["scan_id"] == "selected" and event["attempt_id"] == "current"
    assert event["gemini"]["root"]["100g"]["carb"] == "74 мг"
    assert event["fastapi"][0]["carb"] is None
    assert "UNLOGGED PRODUCT" not in line and "gemini" not in result.body


@pytest.mark.asyncio
async def test_second_photo_ignores_nutrients_and_unusable_identity(jpeg):
    from api.nutrition.scanner import recognize_identity

    values = model_output({"100g": {"kcal": 900}, "identity": {
        "name": "  Milk 2%  ", "brand": " ", "barcode": 12345678905, "unexpected": "value",
    }})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: values)) as client:
        assert await recognize_identity(jpeg, client, "fixture-key") == ScanResponse(200, {
            "identity": {"name": "Milk 2%"},
        })


@pytest.mark.asyncio
async def test_provider_timeout_and_conservative_failure(jpeg, caplog):
    async def slow(_):
        await asyncio.sleep(1)

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
        assert await recognize(jpeg, client, "fixture-key", deadline=0.01) == ScanResponse(504, {
            "code": "GEMINI_TIMEOUT",
        })
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"Retry-After": "3"}),
    )) as client:
        assert await recognize(jpeg, client, "fixture-key") == ScanResponse(429, {
            "code": "GEMINI_RATE_LIMITED", "retry_after": "3",
        })
    with caplog.at_level("INFO", logger="api.nutrition.scanner"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: model_output({"100g": {"fat": "0 or 1"}}),
        )) as client:
            assert await recognize(jpeg, client, "fixture-key") == ScanResponse(200, {"bases": []})
    assert "root={'100g': ('fat',)} nested={}" in caplog.text
    assert "0 or 1" not in caplog.text


@pytest.mark.asyncio
async def test_label_numbers_can_have_matching_units_but_never_change_units_or_bases(jpeg):
    values = model_output({
        "100g": {"kcal": "340 ккал", "protein": "8г", "fat": "1 г", "carb": "75 г"},
        "100ml": {"kcal": "70 кДж", "protein": "30 мг", "fat": "0%"},
        "serving": {"serving_quantity": "33,5 мл", "serving_unit": "ml", "kj": "<20 кДж", "carb": "1 g"},
    })
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: values)) as client:
        assert await recognize(jpeg, client, "fixture-key") == ScanResponse(200, {"bases": [
            {"kind": "100g", "quantity": "100", "unit": "g", "energy": {"value": "340", "unit": "kcal"},
             "protein": "8", "fat": "1", "carb": "75"},
            {"kind": "serving", "quantity": "33.5", "unit": "ml", "energy": {"value": "<20", "unit": "kJ"},
             "protein": None, "fat": None, "carb": "1"},
        ]})


@pytest.mark.asyncio
async def test_jpeg_validation(jpeg):
    from fastapi import FastAPI, Request

    app = FastAPI()

    @app.post("/")
    async def upload(request: Request):
        image = await read_jpeg(request)
        return {"size": len(image)}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/", content=jpeg, headers={"Content-Type": "image/jpeg"})).json() == {
            "size": len(jpeg),
        }
        for data, content_type in ((b"\xff\xd8\xffbroken", "image/jpeg"), (jpeg, "text/plain")):
            response = await client.post("/", content=data, headers={"Content-Type": content_type})
            assert response.status_code == 415
        response = await client.post("/", content=b"x" * (4 * 1024 * 1024 + 1),
                                     headers={"Content-Type": "image/jpeg"})
        assert response.status_code == 413
