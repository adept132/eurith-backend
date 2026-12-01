from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db
from api.nutrition import adjustment_service
from api.nutrition.admission import load_account
from api.routers.nutrition import NutritionEpoch
from api.services.app_user_service import get_current_app_user
from api.services.models import AppUser


router = APIRouter(prefix='/nutrition/v1', tags=['nutrition'])
Database = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[AppUser, Depends(get_current_app_user)]


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['adaptive', 'weekly']
    proposal_id: Annotated[str, StringConstraints(pattern=r'^[a-f0-9]{64}$')]
    accept: StrictBool


@router.get('/adjustments')
async def adjustments(user: CurrentUser, db: Database):
    account = await load_account(db, user.id)
    return (await adjustment_service.evaluate(db, account, adjustment_service.utc_now())).wire


@router.put('/adjustments/decision')
async def decision(body: DecisionRequest, user: CurrentUser, db: Database, epoch: NutritionEpoch = None):
    account = await load_account(db, user.id, write=True)
    account.verify_epoch(epoch, legacy_without_epoch=True)
    result = await adjustment_service.decide(db, account, body.kind, body.proposal_id, body.accept,
                                              adjustment_service.utc_now())
    await db.commit()
    return result.wire
