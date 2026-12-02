from uuid import UUID, uuid4

from fastapi import APIRouter, Response
from pydantic import StrictBool
from sqlalchemy import delete

from api.nutrition.adjustment_models import NutritionAdjustmentDecision
from api.nutrition.admission import fail, load_account
from api.nutrition.models import (
    NutritionDay, NutritionEvent, NutritionFood, NutritionGoalRevision, NutritionMeal, NutritionReceipt,
    NutritionSavedItem, NutritionScanAttempt, NutritionScanMedia, NutritionSnapshot,
)
from api.nutrition.schemas import WireModel
from api.nutrition.settings import account_status
from api.nutrition.shared_catalog_models import SharedCatalogReport
from api.routers.nutrition import CurrentUser, Database


router = APIRouter(prefix="/nutrition/v1", tags=["nutrition"])


class ResetRequest(WireModel):
    expected_epoch: UUID
    operation_id: UUID
    confirmed: StrictBool


@router.post("/data/reset")
async def reset_nutrition(body: ResetRequest, user: CurrentUser, db: Database, response: Response):
    if not body.confirmed:
        fail(422, "reset_confirmation_required")
    user_id = user.id
    account = await load_account(db, user_id, write=True)
    account.require_adult()
    response.headers["Cache-Control"] = "no-store"
    state = account.state
    if state is not None and state.last_reset_operation_id == body.operation_id:
        if state.reset_from_epoch != body.expected_epoch:
            fail(409, "epoch_mismatch")
        return await account_status(db, account)

    if state is not None:
        account.verify_epoch(body.expected_epoch)
    state = account.require_ready()
    # Meals and snapshots cascade to their detail tables. Catalog confirmations are independent of scan drafts.
    for model in (NutritionMeal, NutritionFood, NutritionDay, NutritionSavedItem, NutritionGoalRevision,
                  NutritionAdjustmentDecision, NutritionScanAttempt, NutritionScanMedia, NutritionReceipt,
                  NutritionEvent, NutritionSnapshot, SharedCatalogReport):
        await db.execute(delete(model).where(model.app_user_id == user_id))

    # Keep the account's confirmation of the shared birth date and only the latest reset retry identifiers.
    account.profile.mode = None
    account.profile.physical_goal_reviewed_revision = None
    account.profile.training_review_enabled = False
    account.profile.training_review_revision = 0
    state.reset_from_epoch = state.epoch
    state.last_reset_operation_id = body.operation_id
    state.epoch = uuid4()
    state.committed_seq = 0
    result = account.status()
    await db.commit()
    return result
