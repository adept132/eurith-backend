"""Жизненный цикл аккаунта: статус, сводка данных, удаление и его отмена."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from firebase_admin import auth
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import firebase_auth_call, get_current_firebase_claims, get_db
from api.services.account_service import (
    DELETION_GRACE_PERIOD,
    cancel_deletion,
    data_summary,
    lock_active_account,
    purge_at,
    request_deletion,
)
from api.services.app_user_service import get_current_app_user, get_current_app_user_allow_pending
from api.services.models import AppUser, SharedPhysicalGoal
from api.services.physical_goal_service import physical_goal_payload, update_physical_goal

router = APIRouter(prefix="/account", tags=["account"])


class AccountStatusResponse(BaseModel):
    email: str
    display_name: str | None = None
    email_verified: bool = False
    created_at: datetime | None = None
    deletion_requested_at: datetime | None = None
    # Когда данные будут удалены физически (None, если заявки нет).
    purge_at: datetime | None = None
    grace_period_days: int = DELETION_GRACE_PERIOD.days


class DataSummaryResponse(BaseModel):
    """Что именно хранится на сервере — ровно то, что удалит purge_user."""
    workouts: int = 0
    sets: int = 0
    custom_exercises: int = 0
    body_measurements: int = 0
    body_photos: int = 0
    goals: int = 0
    splits: int = 0
    plans: int = 0
    gym_profiles: int = 0
    gym_exercise_setups: int = 0
    exercise_load_preferences: int = 0


class PhysicalGoalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=120)] | None
    expected_revision: Annotated[int, Field(strict=True, ge=0)]

    @field_validator("title")
    @classmethod
    def reject_nul(cls, value: str | None) -> str | None:
        if value is not None and "\0" in value:
            raise ValueError("title must not contain a null character")
        return value


class PhysicalGoalResponse(BaseModel):
    title: str | None
    revision: int


def _status(app_user: AppUser) -> AccountStatusResponse:
    requested = app_user.deletion_requested_at
    return AccountStatusResponse(
        email=app_user.email,
        display_name=app_user.display_name,
        email_verified=bool(app_user.email_verified),
        created_at=app_user.created_at,
        deletion_requested_at=requested,
        purge_at=purge_at(requested) if requested else None,
    )


@router.get("", response_model=AccountStatusResponse)
async def get_account(
    app_user: AppUser = Depends(get_current_app_user_allow_pending),
):
    """Статус аккаунта. Доступен и при поданной заявке на удаление —
    иначе пользователь не смог бы увидеть, до какого числа может передумать."""
    return _status(app_user)


@router.get("/physical-goal", response_model=PhysicalGoalResponse)
async def get_physical_goal(
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    await lock_active_account(db, app_user.id)
    return physical_goal_payload(await db.get(SharedPhysicalGoal, app_user.id))


@router.put("/physical-goal", response_model=PhysicalGoalResponse)
async def put_physical_goal(
    body: PhysicalGoalRequest,
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    await lock_active_account(db, app_user.id, write=True)
    goal = await update_physical_goal(db, app_user.id, body.title, body.expected_revision)
    result = physical_goal_payload(goal)
    await db.commit()
    return result


@router.get("/data-summary", response_model=DataSummaryResponse)
async def get_data_summary(
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user_allow_pending),
):
    return DataSummaryResponse(**await data_summary(db, app_user.id))


@router.post("/deletion", response_model=AccountStatusResponse)
async def request_account_deletion(
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user_allow_pending),
):
    """Подать заявку на удаление. Доступ к приложению закрывается сразу,
    данные удаляются физически через grace period. Повтор не продлевает срок."""
    await request_deletion(db, app_user)
    return _status(app_user)


@router.delete("/deletion", response_model=AccountStatusResponse)
async def cancel_account_deletion(
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user_allow_pending),
):
    """Передумал — заявка снимается, доступ возвращается, данные на месте."""
    await cancel_deletion(db, app_user)
    return _status(app_user)


@router.post("/sessions/revoke", status_code=204)
async def revoke_account_sessions(
    claims: dict = Depends(get_current_firebase_claims),
):
    """Revoke all Firebase sessions shared by Eurith and Nutrition."""
    # At whole-second precision, an immediate revoke must still advance the
    # marker past the caller's sign-in, including a just-created account.
    delay = claims["auth_time"] + 1 - time.time()
    if delay > 0:
        await asyncio.sleep(delay)
    await firebase_auth_call(auth.revoke_refresh_tokens, claims["uid"])
