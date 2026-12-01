from fastapi import APIRouter

from api.nutrition.admission import load_account
from api.nutrition.guided import (
    GuidedInputs, GuidedTargetsRequest, WeightEntryRequest, confirm_guided_targets, estimate, guided_context, save_weight,
    weight_observations,
)
from api.nutrition.settings import account_status
from api.routers.nutrition import CurrentUser, Database, NutritionEpoch


router = APIRouter(prefix="/nutrition/v1/guided", tags=["nutrition"])


@router.get("/context")
async def context(user: CurrentUser, db: Database):
    return await guided_context(db, await load_account(db, user.id))


@router.post("/estimate")
async def preview(body: GuidedInputs, user: CurrentUser, db: Database):
    return estimate(await load_account(db, user.id), body)


@router.put("/targets")
async def targets(body: GuidedTargetsRequest, user: CurrentUser, db: Database, epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch, legacy_without_epoch=body.physical_goal_revision is None)
    await confirm_guided_targets(db, account, body)
    result = await account_status(db, account)
    await db.commit()
    return result


@router.post("/weight")
async def record_weight(body: WeightEntryRequest, user: CurrentUser, db: Database):
    account = await load_account(db, user.id, write=True)
    result = await save_weight(db, account, body)
    await db.commit()
    return result


@router.get("/weights")
async def weights(user: CurrentUser, db: Database):
    account = await load_account(db, user.id)
    account.require_adult()
    return {"weights": await weight_observations(db, user.id, limit=100)}
