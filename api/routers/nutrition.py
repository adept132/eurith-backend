import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db
from api.nutrition.admission import confirm_birth_date, fail, load_account, setup_diary
from api.nutrition.ledger import apply_operation
from api.nutrition.restore import pull, read_snapshot, start_snapshot
from api.nutrition.schemas import (
    BirthDateRequest, BootstrapRequest, CalendarDate, DayStatusRequest, ManualTargetsRequest,
    PhysicalGoalLinkRequest, PhysicalGoalRevisionRequest, PushRequest,
)
from api.nutrition.settings import (
    account_status, require_physical_goal_review, set_day_status, set_manual_targets, set_physical_goal_link,
)
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser


router = APIRouter(prefix="/nutrition/v1", tags=["nutrition"])
CurrentUser = Annotated[AppUser, Depends(get_current_app_user)]
Database = Annotated[AsyncSession, Depends(get_db)]
NutritionEpoch = Annotated[UUID | None, Header(alias="X-Nutrition-Epoch")]


@router.get("/sync/status")
async def sync_status(user: CurrentUser, db: Database):
    return await account_status(db, await load_account(db, user.id))


@router.put("/physical-goal/link")
async def link_physical_goal(body: PhysicalGoalLinkRequest, user: CurrentUser, db: Database,
                             epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch)
    await set_physical_goal_link(db, account, body.linked, body.expected_revision)
    result = await account_status(db, account)
    await db.commit()
    return result


@router.put("/physical-goal/keep")
async def keep_physical_goal_targets(body: PhysicalGoalRevisionRequest, user: CurrentUser, db: Database,
                                     epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch)
    await require_physical_goal_review(db, account, body.expected_revision)
    account.profile.physical_goal_reviewed_revision = body.expected_revision
    result = await account_status(db, account)
    await db.commit()
    return result


@router.put("/onboarding/birth-date")
async def birth_date(body: BirthDateRequest, user: CurrentUser, db: Database):
    account = await load_account(db, user.id, write=True)
    confirm_birth_date(db, account, body)
    result = await account_status(db, account)
    await db.commit()
    return result


@router.put("/onboarding/diary-only")
async def diary_only(user: CurrentUser, db: Database, epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch, legacy_without_epoch=True)
    setup_diary(db, account)
    result = await account_status(db, account)
    await db.commit()
    return result


@router.put("/onboarding/manual-targets")
async def manual_targets(body: ManualTargetsRequest, user: CurrentUser, db: Database, epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch, legacy_without_epoch=body.physical_goal_revision is None)
    await set_manual_targets(db, account, body)
    result = await account_status(db, account)
    await db.commit()
    return result


@router.put("/diary/days/{diary_date}")
async def diary_day(diary_date: CalendarDate, body: DayStatusRequest, user: CurrentUser, db: Database,
                    epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch, legacy_without_epoch=True)
    result = await set_day_status(db, account, diary_date, body)
    await db.commit()
    return result


async def parse_push(request: Request) -> PushRequest:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024 * 1024:
            fail(413, "push_too_large")
        body.extend(chunk)
    try:
        raw = json.loads(body)
        if isinstance(raw, dict) and "protocol_version" in raw and raw["protocol_version"] != 1:
            fail(426, "protocol_unsupported")
        return PushRequest.model_validate(raw)
    except (ValueError, ValidationError):
        fail(422, "push_invalid")


@router.post("/sync/push")
async def sync_push(request: Request, user: CurrentUser, db: Database):
    body = await parse_push(request)
    user_id = user.id
    receipts = []
    for operation in body.operations:
        account = await load_account(db, user_id, write=True)
        if account.state is not None:
            account.verify_epoch(body.epoch)
        state = account.require_ready()
        receipts.append(await apply_operation(db, user_id, state, operation))
        await db.commit()
    return {"receipts": receipts}


@router.get("/sync/pull")
async def sync_pull(user: CurrentUser, db: Database,
                    cursor: Annotated[str | None, Query(max_length=2048)] = None,
                    limit: Annotated[int, Query(ge=1, le=200)] = 200):
    account = await load_account(db, user.id)
    return await pull(db, account, cursor, limit)


@router.post("/sync/bootstrap")
async def sync_bootstrap(body: BootstrapRequest, user: CurrentUser, db: Database):
    account = await load_account(db, user.id, write=True)
    if account.state is not None:
        account.verify_epoch(body.epoch)
    account.require_ready()
    result = await start_snapshot(db, account, body.bootstrap_id)
    await db.commit()
    return result


@router.get("/sync/bootstrap/{snapshot_id}")
async def sync_bootstrap_page(snapshot_id: UUID, page_token: Annotated[str, Query(max_length=2048)],
                              user: CurrentUser, db: Database):
    account = await load_account(db, user.id)
    return await read_snapshot(db, account, snapshot_id, page_token)
