from api.services.scheduling_engine import active_calendar_clause
from datetime import date
from fastapi import APIRouter, Depends, HTTPException, Query
from typing import Literal
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.services.app_user_service import get_current_app_user
from api.services.models import UserCalendarDay, WorkoutPlan,AppUserProfile
from api.services.scheduling_engine import SchedulingEngine
from app.database import get_session

router = APIRouter(prefix="/calendar", tags=["Calendar Workspace"])

async def calendar_today(session: AsyncSession, app_user_id: int) -> date:
    """Use the account's clock; a viewed date must never advance a live block."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    profile = (await session.execute(select(AppUserProfile).where(
        AppUserProfile.app_user_id == app_user_id))).scalar_one_or_none()
    try:
        tz = ZoneInfo(getattr(profile, 'timezone', None) or 'UTC')
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    return datetime.now(tz).date()


@router.get('/assignment-preview')
async def preview_plan_assignment(target_date:date,
        scope:Literal['date','same_slot','all_similar_days','all_similar_type_days'],
        day_tag:str=Query(min_length=1,max_length=50),
        session:AsyncSession=Depends(get_session),current_user=Depends(get_current_app_user)):
    """Disclose actual bulk scope before a manual draft has been saved."""
    from datetime import datetime,timezone
    from zoneinfo import ZoneInfo,ZoneInfoNotFoundError
    from api.schemas.plan import PlanAssignmentRequest
    from api.services.plan_assignment import describe_assignment
    profile=(await session.execute(select(AppUserProfile).where(AppUserProfile.app_user_id==current_user.id))).scalar_one_or_none()
    try:tz=ZoneInfo(getattr(profile,'timezone',None) or 'UTC')
    except (ZoneInfoNotFoundError,ValueError):tz=timezone.utc
    today=datetime.now(tz).date()
    rows=list((await session.execute(select(UserCalendarDay).where(
        UserCalendarDay.app_user_id==current_user.id,active_calendar_clause(),
        UserCalendarDay.target_date>=today).order_by(UserCalendarDay.target_date))).scalars().all())
    reference=next((day for day in rows if day.target_date==target_date),None)
    if reference is None or reference.day_tag!=day_tag:raise HTTPException(409,'Selected date is unavailable for this training day')
    try:return describe_assignment(rows,reference,PlanAssignmentRequest(scope=scope,target_date=target_date),today)
    except ValueError as error:raise HTTPException(409,str(error)) from error


@router.get("/day/{local_date}")
async def get_day_context(
        local_date: date,
        session: AsyncSession = Depends(get_session),
        current_user = Depends(get_current_app_user)
):
    # 1. ТИХО ПРОВЕРЯЕМ И ДОСТРАИВАЕМ ГОРИЗОНТ
    await SchedulingEngine.ensure_horizon(session, current_user.id, await calendar_today(session, current_user.id))

    # 2. Ищем контекст дня
    stmt = (
        select(UserCalendarDay)
        .where(
            active_calendar_clause(),
            UserCalendarDay.app_user_id == current_user.id,
            UserCalendarDay.target_date == local_date
        )
        .options(selectinload(UserCalendarDay.plan))
    )
    result = await session.execute(stmt)
    cal_day = result.scalar_one_or_none()

    if not cal_day:
        return {"status": "empty"}

    # 3. Идеальный контракт данных для фронтенда
    response = {
        "calendar_day_id": cal_day.id,
        "status": cal_day.status,
        "is_rest_day": cal_day.is_rest_day,
        "is_blackout": cal_day.is_blackout,
        "date": cal_day.target_date.strftime("%Y-%m-%d"),
        "meta": {  # <--- Теперь фронтенд найдет свои теги!
            "meso_tag": cal_day.meso_tag,
            "micro_tag": cal_day.micro_tag,
            "phase_number": cal_day.mesocycle_phase_number,
            "day_name": cal_day.day_tag
        },
        "plan": None # По умолчанию Свободная тренировка (без плана)
    }

    # Если план реально привязан, отдаем его данные
    if cal_day.plan and not cal_day.is_rest_day and not cal_day.is_blackout:
        response["plan"] = {
            "id": cal_day.plan.id,
            "name": cal_day.plan.name
        }

    return response

@router.get("/range")
async def get_calendar_range(
        start_date: date,
        end_date: date,
        session: AsyncSession = Depends(get_session),
        current_user = Depends(get_current_app_user)
):
    """Выгружает кусок реального календаря для отрисовки сетки на фронтенде."""
    await SchedulingEngine.ensure_horizon(session, current_user.id, await calendar_today(session, current_user.id))
    stmt = (
        select(UserCalendarDay)
        .where(
            active_calendar_clause(),
            UserCalendarDay.app_user_id == current_user.id,
            UserCalendarDay.target_date >= start_date,
            UserCalendarDay.target_date <= end_date
        )
        .order_by(UserCalendarDay.target_date)
    )
    result = await session.execute(stmt)
    days = result.scalars().all()

    # Форматируем ответ так, чтобы фронтенду (твоей ScheduleModal)
    # было удобно положить это в свой scheduleMap
    calendar_map = []
    for d in days:
        calendar_map.append({
            "date": d.target_date.strftime("%Y-%m-%d"),
            "is_blackout": d.is_blackout,
            "is_rest_day": d.is_rest_day,
            "status": d.status,
            "day_name": d.day_tag if not d.is_rest_day else "Отдых",
            "micro_tag": d.micro_tag,
            "microcycle_day_number": d.microcycle_day_number,
            "user_microcycle_id": d.user_microcycle_id,
            "plan_id": d.plan_id
        })

    return {"calendar": calendar_map}

@router.get("/day-by-id/{day_id}")
async def get_day_by_id(
        day_id: int,
        session: AsyncSession = Depends(get_session),
        current_user = Depends(get_current_app_user)
):
    await SchedulingEngine.ensure_horizon(session, current_user.id, await calendar_today(session, current_user.id))
    stmt = (
        select(UserCalendarDay)
        .where(
            UserCalendarDay.id == day_id,
            active_calendar_clause(),
            UserCalendarDay.app_user_id == current_user.id
        )
        .options(selectinload(UserCalendarDay.plan))
    )
    result = await session.execute(stmt)
    cal_day = result.scalar_one_or_none()

    if not cal_day:
        return {"status": "empty"}

    return {
        "calendar_day_id": cal_day.id,
        "status": cal_day.status,
        "is_rest_day": cal_day.is_rest_day,
        "is_blackout": cal_day.is_blackout,
        "date": cal_day.target_date.strftime("%Y-%m-%d"),
        "meta": {
            "meso_tag": cal_day.meso_tag,
            "micro_tag": cal_day.micro_tag,
            "phase_number": cal_day.mesocycle_phase_number,
            "day_name": cal_day.day_tag
        },
        "plan": {"id": cal_day.plan.id, "name": cal_day.plan.name} if cal_day.plan else None
    }
