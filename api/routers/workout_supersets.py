import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from api.schemas.circuit import CircuitAttempt, CircuitFact
from pydantic import BaseModel

from api.deps import get_db
from api.schemas.supersets import (
    AddExerciseToSupersetRequest,
    AddNewExerciseToSupersetRequest,
    RemoveExerciseFromSupersetRequest,
    SupersetFlowResponse, StartSupersetResponse,
)
from api.services.app_user_service import get_current_app_user
from api.services.workout_superset_service import WorkoutSupersetService
from api.services.models import AppUser, WorkoutSessionExercise, WorkoutSession

router = APIRouter(prefix="/workout-supersets", tags=["workout-supersets"])


class CircuitHistoryItem(BaseModel):
    attempt: CircuitAttempt
    facts: list[CircuitFact]


def _circuit_history_items(workout: WorkoutSession, exercise_id: int):
    facts = [row.circuit_fact for exercise in workout.exercises for row in exercise.sets if row.circuit_fact]
    for attempt in reversed(workout.circuit_attempts or []):
        if (attempt["block"]["mode"] == "timed_amrap" and attempt["status"] == "saved" and
                any(member["exercise_id"] == exercise_id for member in attempt["block"]["members"])):
            yield CircuitHistoryItem(
                attempt=attempt, facts=[fact for fact in facts if fact["position"]["attempt_id"] == attempt["attempt_id"]],
            )


def _matches_circuit_assignment(item: CircuitHistoryItem, assignment, before: datetime | None) -> bool:
    attempt = item.attempt
    if attempt.stop_reason != "deadline" or (before and attempt.started_at >= before):
        return False
    block = attempt.block
    if block.mode != "timed_amrap" or assignment != [
        block.time_limit_seconds,
        [[member.exercise_id, member.metric, member.target, member.load] for member in block.members],
    ]:
        return False
    assigned_loads = {member.member_id: member.load for member in block.members}
    return all(
        fact.position.member_id in assigned_loads and all(
            load == assigned_loads[fact.position.member_id]
            for load in ([segment.load for segment in fact.segments] if fact.segments else [fact.load])
        )
        for fact in item.facts if fact.state == "performed"
    )


@router.get("/circuit-history/{exercise_id}", response_model=list[CircuitHistoryItem])
async def circuit_history(
    exercise_id: int,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
    assignment_key: str | None = Query(default=None, max_length=8000),
    before: datetime | None = None,
):
    query = (
        select(WorkoutSession).where(
            WorkoutSession.app_user_id == app_user.id,
            WorkoutSession.status == "finished",
            WorkoutSession.circuit_attempts.is_not(None),
            WorkoutSession.exercises.any(WorkoutSessionExercise.exercise_id == exercise_id),
        ).options(selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.sets))
        .order_by(WorkoutSession.finished_at.desc(), WorkoutSession.id.desc())
    )
    if assignment_key is None:
        workouts = (await session.scalars(query.limit(50))).all()
        return [item for workout in workouts for item in _circuit_history_items(workout, exercise_id)]
    if before and before.utcoffset() is None:
        raise HTTPException(status_code=422, detail="The circuit history cutoff needs a time zone")
    try:
        assignment = json.loads(assignment_key)
    except (json.JSONDecodeError, RecursionError) as error:
        raise HTTPException(status_code=422, detail="Invalid circuit assignment") from error
    if (not isinstance(assignment, list) or len(assignment) != 2 or
            type(assignment[0]) is not int or assignment[0] <= 0 or not isinstance(assignment[1], list)):
        raise HTTPException(status_code=422, detail="Invalid circuit assignment")
    query = query.where(WorkoutSession.circuit_attempts.contains([{
        "block": {"mode": "timed_amrap", "time_limit_seconds": assignment[0]},
        "status": "saved", "stop_reason": "deadline",
    }]))

    result = await session.stream_scalars(query.execution_options(yield_per=50))
    best: CircuitHistoryItem | None = None
    try:
        async for workout in result:
            for item in _circuit_history_items(workout, exercise_id):
                if _matches_circuit_assignment(item, assignment, before) and (
                    best is None or item.attempt.started_at > best.attempt.started_at
                ):
                    best = item
    finally:
        await result.close()
    return [best] if best else []


@router.get("/{superset_group}", response_model=SupersetFlowResponse)
async def get_superset_flow(
    superset_group: str,
    workout_id: int | None = None,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    data = await WorkoutSupersetService.get_superset_flow(
        session=session,
        app_user_id=app_user.id,
        superset_group=superset_group,
        workout_id=workout_id,
    )
    return SupersetFlowResponse(**data)


@router.post("/{superset_group}/members")
async def add_existing_exercise_to_superset(
    superset_group: str,
    payload: AddExerciseToSupersetRequest,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    stmt = (
        select(WorkoutSessionExercise)
        .join(
            WorkoutSession,
            WorkoutSession.id == WorkoutSessionExercise.workout_session_id,
        )
        .where(
            WorkoutSessionExercise.id == payload.session_exercise_id,
            WorkoutSession.app_user_id == app_user.id,
        )
    )

    result = await session.execute(stmt)
    target_exercise = result.scalar_one_or_none()

    if target_exercise is None:
        raise HTTPException(status_code=404, detail="Упражнение не найдено")

    await ensure_exercise_not_duplicated_in_superset(
        session=session,
        superset_group=superset_group,
        exercise_id=target_exercise.exercise_id,
        exclude_session_exercise_id=target_exercise.id,
    )

    await WorkoutSupersetService.add_existing_exercise_to_superset(
        session=session,
        app_user_id=app_user.id,
        superset_group=superset_group,
        session_exercise_id=payload.session_exercise_id,
    )
    return {"ok": True}


@router.post("/{superset_group}/add-exercise")
async def add_new_exercise_to_superset(
    superset_group: str,
    payload: AddNewExerciseToSupersetRequest,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    await ensure_exercise_not_duplicated_in_superset(
        session=session,
        superset_group=superset_group,
        exercise_id=payload.exercise_id,
    )

    # Прокидываем target_sets в сервис
    item = await WorkoutSupersetService.add_new_exercise_to_superset(
        session=session,
        app_user_id=app_user.id,
        superset_group=superset_group,
        exercise_id=payload.exercise_id,
        target_sets=payload.target_sets, # <--- ДОБАВЛЯЕМ ПЕРЕДАЧУ ПАРАМЕТРА
    )
    return {"session_exercise_id": item.id}


@router.post("/{superset_group}/remove-member")
async def remove_exercise_from_superset(
    superset_group: str,
    payload: RemoveExerciseFromSupersetRequest,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    await WorkoutSupersetService.remove_exercise_from_superset(
        session=session,
        app_user_id=app_user.id,
        superset_group=superset_group,
        session_exercise_id=payload.session_exercise_id,
    )
    return {"ok": True}

@router.delete("/{superset_group}")
async def delete_superset(
    superset_group: str,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    await WorkoutSupersetService.delete_superset(
        session=session,
        app_user_id=app_user.id,
        superset_group=superset_group,
    )
    return {"ok": True}

@router.post(
    "/session-exercises/{session_exercise_id}/start",
    response_model=StartSupersetResponse,
)
async def start_superset_endpoint(
    session_exercise_id: int,
    db: AsyncSession = Depends(get_db),
):
    try:
        session_exercise = await WorkoutSupersetService.start_superset(db, session_exercise_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    return StartSupersetResponse(
        superset_group=session_exercise.superset_group,
        session_exercise_id=session_exercise.id,
    )

async def ensure_exercise_not_duplicated_in_superset(
    session: AsyncSession,
    superset_group: str,
    exercise_id: int,
    exclude_session_exercise_id: int | None = None,
) -> None:
    stmt = select(WorkoutSessionExercise).where(
        WorkoutSessionExercise.superset_group == superset_group,
        WorkoutSessionExercise.exercise_id == exercise_id,
    )

    result = await session.execute(stmt)
    existing_items = result.scalars().all()

    if exclude_session_exercise_id is not None:
        existing_items = [
            item for item in existing_items
            if item.id != exclude_session_exercise_id
        ]

    if existing_items:
        raise HTTPException(
            status_code=400,
            detail="Это упражнение уже добавлено в данный суперсет.",
        )
