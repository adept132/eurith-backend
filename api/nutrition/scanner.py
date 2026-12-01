import asyncio
from base64 import b64encode
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import logging
from pathlib import Path
import re
from time import time

import httpx
from fastapi import Request
from PIL import Image
from starlette.concurrency import run_in_threadpool

from api.nutrition.admission import fail


logger = logging.getLogger(__name__)
SCAN_PROBE_FILE = Path("/tmp/eurith-nutrition-scan-probe.json")
IMAGE_LIMIT = 4 * 1024 * 1024
SIDE_LIMIT = 1800
PROVIDER_DEADLINE = 20
MODEL = "google/gemini-3.5-flash-lite"
IDENTITY_FIELDS = (
    'If clearly visible, include an "identity" object with "name" (the full printed product variant), '
    '"brand", and "barcode" (a string containing the printed retail barcode digits, including leading zeros). '
    'Keep the printed language. Omit unreadable or uncertain fields and omit the object when all fields are missing. '
    'Do not infer or translate product information.'
)
REGION_PROMPT = (
    'Include a "regions" object when you can tightly locate the printed evidence. Coordinates are integers '
    'from 0 to 1000 as [top, left, bottom, right], relative to the submitted image. '
    'Use "nutrition" for the table including its calculation bases, and "identity" for the printed product '
    'name, brand or barcode. Omit uncertain regions and areas that include unrelated surroundings. '
)
PROMPT = (
    'Read the printed nutrition declaration in the label\'s language. Keep the specified JSON keys in English. '
    'Return one JSON object with keys for the explicitly printed calculation bases: "100g", "100ml", '
    '"serving" (the serving column or US Nutrition Facts serving values). Under each selected key '
    'return "kcal", "protein", "fat", "carb". Values are calories in kcal and total protein, total fat '
    'and total carbohydrate in grams. Return numbers or numeric strings without units, including for Russian '
    'labels (for example, "8" instead of "8г" and "340" instead of "340 ккал"). Use the printed kcal figure. If energy is printed only in kJ, '
    'return "kj" instead of "kcal". Under "serving", include "serving_quantity" and "serving_unit" '
    '("g" or "ml") only when an explicit serving weight or volume is printed. Keep a printed figure\'s '
    'qualifier, using a string such as "<0.5". Do not infer missing values, convert units or bases, '
    'or use a % Daily Value column. Use null for a value you cannot read. Omit a basis that is not '
    'printed. Ignore marketing claims and repeated copies of the same declaration. '
    f'{IDENTITY_FIELDS} {REGION_PROMPT} Return only JSON.'
)
IDENTITY_PROMPT = (
    f'Read only product identifiers visible on the food packaging. {IDENTITY_FIELDS} '
    f'Ignore the nutrition declaration. {REGION_PROMPT} Return only JSON.'
)
LABEL_AMOUNT = re.compile(r"(?P<amount>[<>≤≥~]?\s*[0-9]{1,7}(?:[.,][0-9]{1,8})?)\s*(?P<unit>[a-zа-яё]+)?\.?")
RETAIL_BARCODE = re.compile(r"(?:[0-9]{8}|[0-9]{12,14})")
PRINTED_UNITS = {
    "g": {"g", "г", "gram", "grams", "грамм", "грамма", "граммов"},
    "ml": {"ml", "мл"},
    "kcal": {"kcal", "ккал"},
    "kj": {"kj", "кдж"},
}
PROBE_AMOUNT = re.compile(r"[<>≤≥~]?\s*[0-9]{1,7}(?:[.,][0-9]{1,8})?\s*(?:kcal|kj|ккал|кдж|грамм(?:ов|а)?|grams?|мг|mg|мл|ml|г|g|%)?\.?", re.I)


@dataclass(frozen=True)
class ScanResponse:
    status: int
    body: dict
    regions: tuple[tuple[str, tuple[int, int, int, int]], ...] = ()
    reported_nutrition: dict | None = field(default=None, compare=False, repr=False)


def photo_regions(card: dict):
    fields = card.get("regions")
    if not isinstance(fields, dict):
        return ()
    regions = []
    for kind in ("nutrition", "identity"):
        box = fields.get(kind)
        if not isinstance(box, list) or len(box) != 4 or any(type(value) is not int for value in box):
            continue
        top, left, bottom, right = box
        if 0 <= top < bottom <= 1000 and 0 <= left < right <= 1000:
            regions.append((kind, (top, left, bottom, right)))
    return tuple(regions)


def _valid_jpeg(data: bytes) -> bool:
    try:
        with Image.open(BytesIO(data), formats=["JPEG"]) as photo:
            if not 0 < max(photo.size) <= SIDE_LIMIT:
                return False
            photo.load()
            return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


async def read_jpeg(request: Request) -> bytes:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "image/jpeg":
        fail(415, "INVALID_JPEG")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > IMAGE_LIMIT:
            fail(413, "IMAGE_TOO_LARGE")
        body.extend(chunk)
    jpeg = bytes(body)
    if not await run_in_threadpool(_valid_jpeg, jpeg):
        fail(415, "INVALID_JPEG")
    return jpeg


def _nutrient(value, unit: str, *, qualifier: bool = True) -> str | None:
    if type(value) not in (str, int, Decimal):
        return None
    text = (format(value, "f") if isinstance(value, Decimal) and -8 <= value.adjusted() <= 6
            else str(value)).strip().casefold()
    match = LABEL_AMOUNT.fullmatch(text)
    if not match:
        return None
    printed = match["unit"]
    amount = match["amount"]
    if (printed and printed not in PRINTED_UNITS[unit]) or (not printed and text.endswith(".")):
        return None
    if not qualifier and not amount[0].isdigit():
        return None
    return "".join(amount.split()).replace(",", ".")


def _bases(card: dict) -> list[dict]:
    bases = []
    for kind, quantity, unit in (("100g", "100", "g"), ("100ml", "100", "ml"), ("serving", None, "serving")):
        fields = card.get(kind)
        if not isinstance(fields, dict):
            continue
        serving_unit = fields.get("serving_unit")
        if kind == "serving" and serving_unit in ("g", "ml"):
            printed = _nutrient(fields.get("serving_quantity"), serving_unit, qualifier=False)
            if printed and Decimal(printed) > 0:
                quantity, unit = printed, serving_unit
        kcal = _nutrient(fields.get("kcal"), "kcal")
        kj = _nutrient(fields.get("kj"), "kj")
        energy = {"value": kcal, "unit": "kcal"} if kcal else {"value": kj, "unit": "kJ"} if kj else None
        macros = {key: _nutrient(fields.get(key), "g") for key in ("protein", "fat", "carb")}
        if energy is not None or any(value is not None for value in macros.values()):
            bases.append({"kind": kind, "quantity": quantity, "unit": unit, "energy": energy, **macros})
    return bases


def _basis_shape(card) -> dict:
    if not isinstance(card, dict):
        return {}
    return {
        kind: tuple(field for field in ("kcal", "kj", "protein", "fat", "carb") if values.get(field) is not None)
        for kind in ("100g", "100ml", "serving") if isinstance((values := card.get(kind)), dict)
    }


def _reported_values(card) -> dict:
    if not isinstance(card, dict):
        return {}
    bases = {}
    for kind in ("100g", "100ml", "serving"):
        fields = card.get(kind)
        if not isinstance(fields, dict):
            continue
        values = {}
        for key in ("kcal", "kj", "protein", "fat", "carb", "serving_quantity", "serving_unit"):
            if key not in fields:
                continue
            value = fields[key]
            if value is None:
                values[key] = None
            elif key == "serving_unit" and type(value) is str and value in ("g", "ml"):
                values[key] = value
            elif type(value) in (str, Decimal, int) and PROBE_AMOUNT.fullmatch(str(value).strip()):
                values[key] = str(value).strip()
            else:
                values[key] = "<unsupported value>"
        bases[kind] = values
    return bases


def log_scan_probe(user_id, scan_id, attempt_id, result: ScanResponse) -> None:
    try:
        target = json.loads(SCAN_PROBE_FILE.read_text(encoding="utf-8"))
        if target["user_id"] != user_id or time() >= target["expires_at"]:
            return
    except (OSError, ValueError, KeyError, TypeError):
        return
    logging.getLogger("uvicorn.error").info("NUTRITION_SCAN_PROBE %s", json.dumps({
        "scan_id": str(scan_id), "attempt_id": str(attempt_id), "status": result.status,
        "gemini": result.reported_nutrition, "fastapi": result.body.get("bases", []),
        "error": result.body.get("code"),
    }, ensure_ascii=False))


def _identity(card: dict) -> dict[str, str]:
    fields = card.get("identity")
    if not isinstance(fields, dict):
        return {}
    identity = {}
    for key in ("name", "brand"):
        value = fields.get(key)
        if isinstance(value, str):
            value = " ".join(value.split())
            if 0 < len(value) <= 160 and value.isprintable():
                identity[key] = value
    barcode = fields.get("barcode")
    if isinstance(barcode, str) and RETAIL_BARCODE.fullmatch(barcode.strip()):
        identity["barcode"] = barcode.strip()
    return identity


def _retry_after(raw: str | None) -> str | None:
    # Preserve both Retry-After forms. Exclude control characters and oversized headers.
    if raw and len(raw) <= 80 and raw.isascii() and raw.isprintable():
        return raw
    return None


async def recognize(jpeg: bytes, client: httpx.AsyncClient, key: str,
                    deadline: float = PROVIDER_DEADLINE) -> ScanResponse:
    return await _recognize(jpeg, client, key, deadline, identity_only=False)


async def recognize_identity(jpeg: bytes, client: httpx.AsyncClient, key: str,
                             deadline: float = PROVIDER_DEADLINE) -> ScanResponse:
    return await _recognize(jpeg, client, key, deadline, identity_only=True)


async def _recognize(jpeg: bytes, client: httpx.AsyncClient, key: str, deadline: float,
                     *, identity_only: bool) -> ScanResponse:
    try:
        async with asyncio.timeout(deadline):
            response = await client.post("https://openrouter.ai/api/v1/chat/completions",
                                         headers={"Authorization": f"Bearer {key}"}, json={
                "model": MODEL,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": IDENTITY_PROMPT if identity_only else PROMPT},
                    {"type": "image_url", "image_url": {
                        "url": "data:image/jpeg;base64," + b64encode(jpeg).decode("ascii"), "detail": "high",
                    }},
                ]}],
                "reasoning": {"effort": "minimal", "exclude": True},
                "max_tokens": 360 if identity_only else 900,
                "response_format": {"type": "json_object"},
                "provider": {"order": ["google-vertex/global"], "allow_fallbacks": False, "require_parameters": True},
            })
            if response.status_code == 429:
                retry_after = _retry_after(response.headers.get("Retry-After"))
                body = {"code": "GEMINI_RATE_LIMITED"}
                if retry_after is not None:
                    body["retry_after"] = retry_after
                return ScanResponse(429, body)
            response.raise_for_status()
            choice = response.json()["choices"][0]
            if choice.get("finish_reason") != "stop" or choice.get("error"):
                raise ValueError("Incomplete nutrition result")
            card = json.loads(choice["message"]["content"], parse_float=Decimal)
            if not isinstance(card, dict):
                raise ValueError("Invalid nutrition result")
            body = {}
            reported_nutrition = None
            if not identity_only:
                bases = _bases(card)
                nutrition = card.get("nutrition")
                if not bases and isinstance(nutrition, dict):
                    bases = _bases(nutrition)
                body["bases"] = bases
                reported_nutrition = {"root": _reported_values(card), "nutrition": _reported_values(nutrition)}
                if not bases:
                    logger.info("Nutrition scan produced no bases: image=%s root=%s nested=%s",
                                sha256(jpeg).hexdigest()[:16], _basis_shape(card), _basis_shape(nutrition))
            if identity := _identity(card):
                body["identity"] = identity
                if not identity_only:
                    body["identity_sources"] = dict.fromkeys(identity, "nutrition_photo")
            return ScanResponse(200, body, photo_regions(card), reported_nutrition)
    except (TimeoutError, httpx.TimeoutException):
        return ScanResponse(504, {"code": "GEMINI_TIMEOUT"})
    except (httpx.HTTPError, ValueError, AttributeError, KeyError, TypeError, IndexError, RecursionError):
        return ScanResponse(502, {"code": "GEMINI_UNAVAILABLE"})
