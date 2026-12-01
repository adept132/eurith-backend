from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
import httpx
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.deps import get_db
from api.nutrition.admission import fail, load_account
from api.nutrition.models import NutritionScanAttempt
from api.nutrition.scan_media import delete_photos, list_photos, photo_fragments, register_photo, storage_photo, store_fragments
from api.nutrition.scanner import PROVIDER_DEADLINE, ScanResponse, log_scan_probe, read_jpeg, recognize, recognize_identity
from api.routers.nutrition import NutritionEpoch
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser


router = APIRouter(prefix="/nutrition/v1", tags=["nutrition"])
PATH = "/label-scans/{scan_id}/attempts/{attempt_id}"
PHOTO_PATH = "/label-scan-photos"
SCAN_POLICY_HEADER = "X-Nutrition-Scan-Policy"
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[AppUser, Depends(get_current_app_user)]


def response(result: ScanResponse) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if retry_after := result.body.get("retry_after"):
        headers["Retry-After"] = retry_after
    return JSONResponse(result.body, status_code=result.status, headers=headers)


def read_attempt(attempt: NutritionScanAttempt | None, now: datetime) -> ScanResponse:
    if attempt is None or attempt.expires_at <= now:
        return ScanResponse(404, {"code": "ATTEMPT_UNKNOWN"})
    if attempt.status is not None:
        return ScanResponse(attempt.status, attempt.result)
    if attempt.deadline_at <= now:
        return ScanResponse(504, {"code": "GEMINI_TIMEOUT"})
    return ScanResponse(202, {"code": "PENDING"})


async def scan_epoch(db: AsyncSession, user_id: int, expected_epoch: UUID | None, *,
                     legacy_without_epoch: bool = False) -> UUID:
    account = await load_account(db, user_id)
    account.verify_epoch(expected_epoch, legacy_without_epoch=legacy_without_epoch)
    return account.require_ready().epoch


async def call_provider(jpeg: bytes, key: str) -> ScanResponse:
    async with httpx.AsyncClient(timeout=None) as client:
        return await recognize(jpeg, client, key)


async def call_identity_provider(jpeg: bytes, key: str) -> ScanResponse:
    async with httpx.AsyncClient(timeout=None) as client:
        return await recognize_identity(jpeg, client, key)


@router.post(PATH)
async def submit_scan(scan_id: UUID, attempt_id: UUID, request: Request, user: CurrentUser, db: Database,
                      expected_epoch: NutritionEpoch = None):
    user_id = user.id
    retain_photo = request.headers.get(SCAN_POLICY_HEADER) == "1"
    epoch = await scan_epoch(db, user_id, expected_epoch, legacy_without_epoch=True)
    await db.commit()
    jpeg = await read_jpeg(request)
    digest = sha256(jpeg).hexdigest()
    await scan_epoch(db, user_id, epoch)
    now = datetime.now(timezone.utc)
    key = dict(app_user_id=user_id, epoch=epoch, scan_id=scan_id, attempt_id=attempt_id)
    # A conflicting insert waits for the registering transaction to commit, then reads its outcome.
    prior = await db.get(NutritionScanAttempt, key)
    if prior is not None and prior.expires_at > now:
        if prior.jpeg_sha256 != digest:
            fail(409, "ATTEMPT_CONFLICT")
        return response(read_attempt(prior, now))
    provider_key = os.environ.get("NUTRITION_SCAN_OPENROUTER_API_KEY", "").strip()
    if not provider_key:
        return response(ScanResponse(503, {"code": "SCANNER_UNAVAILABLE"}))
    await db.execute(delete(NutritionScanAttempt).where(NutritionScanAttempt.expires_at <= now))
    registration = insert(NutritionScanAttempt).values(
        **key, jpeg_sha256=digest, photos_managed=retain_photo,
        deadline_at=now + timedelta(seconds=PROVIDER_DEADLINE + 2), expires_at=now + timedelta(hours=24),
    ).on_conflict_do_nothing().returning(NutritionScanAttempt.attempt_id)
    created = (await db.execute(registration)).scalar_one_or_none()
    if created is None:
        prior = await db.get(NutritionScanAttempt, key, populate_existing=True)
        if prior is not None and prior.jpeg_sha256 != digest:
            fail(409, "ATTEMPT_CONFLICT")
        return response(read_attempt(prior, datetime.now(timezone.utc)))
    if retain_photo:
        await register_photo(db, user_id, epoch, scan_id, digest, await run_in_threadpool(storage_photo, jpeg), now)
    await db.commit()

    result = await call_provider(jpeg, provider_key)
    regions = tuple((kind, box) for kind, box in result.regions
                    if result.body.get("bases" if kind == "nutrition" else "identity"))
    fragments = await run_in_threadpool(photo_fragments, jpeg, regions) if retain_photo and regions else {}
    await scan_epoch(db, user_id, epoch)
    saved = await db.get(NutritionScanAttempt, key)
    if saved is None:
        return response(read_attempt(None, datetime.now(timezone.utc)))
    saved.status, saved.result = result.status, result.body
    await store_fragments(db, user_id, epoch, scan_id, datetime.now(timezone.utc), fragments)
    await db.commit()
    log_scan_probe(user_id, scan_id, attempt_id, result)
    return response(result)


@router.get(PATH)
async def scan_status(scan_id: UUID, attempt_id: UUID, user: CurrentUser, db: Database):
    epoch = (await load_account(db, user.id)).require_ready().epoch
    attempt = await db.get(NutritionScanAttempt, (user.id, epoch, scan_id, attempt_id))
    return response(read_attempt(attempt, datetime.now(timezone.utc)))


def identity_attempt_error(attempt: NutritionScanAttempt | None) -> ScanResponse | None:
    original = read_attempt(attempt, datetime.now(timezone.utc))
    if original.status == 404:
        return original
    if original.status != 200 or not original.body.get("bases"):
        return ScanResponse(409, {"code": "NUTRITION_RESULT_REQUIRED"})
    return None


@router.post(f"{PATH}/identity")
async def submit_scan_identity(scan_id: UUID, attempt_id: UUID, request: Request, user: CurrentUser, db: Database,
                              expected_epoch: NutritionEpoch = None):
    user_id = user.id
    retain_photo = request.headers.get(SCAN_POLICY_HEADER) == "1"
    epoch = await scan_epoch(db, user_id, expected_epoch, legacy_without_epoch=True)
    key = (user_id, epoch, scan_id, attempt_id)
    if error := identity_attempt_error(await db.get(NutritionScanAttempt, key)):
        return response(error)
    await db.commit()

    jpeg = await read_jpeg(request)
    provider_key = os.environ.get("NUTRITION_SCAN_OPENROUTER_API_KEY", "").strip()
    if not provider_key:
        return response(ScanResponse(503, {"code": "SCANNER_UNAVAILABLE"}))
    await scan_epoch(db, user_id, epoch)
    await db.commit()
    result = await call_identity_provider(jpeg, provider_key)
    regions = tuple((kind, box) for kind, box in result.regions if kind == "identity")
    fragments = await run_in_threadpool(photo_fragments, jpeg, regions) if retain_photo and regions else {}
    await scan_epoch(db, user_id, epoch)
    if result.status != 200:
        return response(result)

    # Read the latest identity under the row lock. Other photos may finish while the model is running.
    attempt = await db.get(NutritionScanAttempt, key, populate_existing=True, with_for_update=True)
    if error := identity_attempt_error(attempt):
        return response(error)
    original = attempt.result.get("identity", {})
    observed = result.body.get("identity", {})
    for field in original.keys() & observed.keys():
        if " ".join(original[field].casefold().split()) != " ".join(observed[field].casefold().split()):
            return response(ScanResponse(409, {"code": "IDENTITY_CONFLICT"}))
    combined = {**observed, **original}
    if combined != original:
        sources = {**dict.fromkeys(combined.keys() - original.keys(), "identity_photo"),
                   **dict.fromkeys(original, "nutrition_photo"), **attempt.result.get("identity_sources", {})}
        attempt.result = {**attempt.result, "identity": combined, "identity_sources": sources}
        if fragment := fragments.get("identity_fragment"):
            await store_fragments(db, user_id, epoch, scan_id, datetime.now(timezone.utc),
                                  {"extra_identity_fragment": fragment})
    await db.commit()
    return response(ScanResponse(200, {"identity": combined} if combined else {}))


@router.get(PHOTO_PATH)
async def scan_photos(user: CurrentUser, db: Database, reply: Response,
                      before: Annotated[str | None, Query(max_length=160)] = None):
    epoch = (await load_account(db, user.id)).require_ready().epoch
    reply.headers["Cache-Control"] = "no-store"
    return await list_photos(db, user.id, epoch, datetime.now(timezone.utc), before)


@router.delete(PHOTO_PATH + "/{scan_id}", status_code=204)
async def remove_scan_photos(scan_id: UUID, user: CurrentUser, db: Database,
                             expected_epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(expected_epoch)
    epoch = account.require_ready().epoch
    await delete_photos(db, user.id, epoch, scan_id, datetime.now(timezone.utc))
    await db.commit()
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
