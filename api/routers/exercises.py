from typing import Optional, List
from uuid import UUID

from sqlalchemy import cast, func, or_, select, case, desc, update, exists
from sqlalchemy.dialects.postgresql import JSONPATH
from fastapi import APIRouter, Depends, Query, HTTPException, status, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.deps import get_db
from api.schemas.workouts import ExerciseShortResponse
from api.services.app_user_service import get_current_app_user
from api.services.exercise_search_service import ExerciseSearchService
from api.services.exercise_utils import get_base_exercise_query
from api.services.exercise_media import technique_media
from api.services.fatigue_tiers import calculate_fatigue_tier
from api.services.heuristics import HeuristicsEngine
from app.database import get_session
from api.services.models import Exercise, WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet, AppUser, WorkoutPlanExercise, UserExerciseNote, UserExercisePreference
from api.services.progression.records_repository import load_variant_key
from api.schemas.exercises import (
    ExerciseListItemResponse,
    ExerciseDetailResponse,
    ExerciseHistoryItemResponse,
    ExerciseHistoryWorkoutDetailResponse,
    ExerciseHistoryWorkoutSetResponse,
    ExerciseLastPerformanceResponse, ExerciseSearchItem, MuscleGroupItem, LastWorkoutResponse,
    ExerciseAlternativeResponse, ReplaceExerciseRequest, CustomExerciseCreate,
    ExerciseNoteRequest, ExerciseNoteResponse,
    ExerciseClassifyRequest, ExerciseClassifyResponse,
    ExercisePreferenceRequest, ExercisePreferenceResponse,
)

router = APIRouter(tags=["exercises"])


from api.schemas.exercises import ReplacementPreviewRequest, ReplacementCandidatesResponse

@router.post('/exercises/replacements/preview')
async def replacement_preview(payload: ReplacementPreviewRequest,
    db: AsyncSession = Depends(get_db), app_user: AppUser = Depends(get_current_app_user)):
    from api.services.replacements.assignment import preview_replacement
    return await preview_replacement(db,app_user.id,payload.model_dump(mode='json'))

@router.post('/exercises/replacements/alternatives', response_model=ReplacementCandidatesResponse)
async def replacement_alternatives(payload: ReplacementPreviewRequest,
    db: AsyncSession = Depends(get_db), app_user: AppUser = Depends(get_current_app_user)):
    from api.services.replacements.context import contextual_alternatives
    return await contextual_alternatives(db,app_user.id,payload.model_dump(mode='json'))

@router.get("/exercises/tracking-capabilities")
async def tracking_capabilities(current_user=Depends(get_current_app_user)):
    from api.services.exercise_tracking.config import capabilities
    return capabilities()



def _thumb_url(request: Request, image_urls, image_approx, catalog_key=None) -> tuple[Optional[str], bool]:
    """Первое фото техники -> абсолютный URL миниатюры + флаг «примерная».
    Работает и для ORM-объекта, и для dict (ветка поиска через ExerciseMatcher)."""
    reviewed = technique_media(catalog_key)
    urls = reviewed["image_urls"] if reviewed is not None else (image_urls or [])
    approx = reviewed["image_approx"] if reviewed is not None else bool(image_approx)
    if not urls:
        return None, approx
    base = str(request.base_url).rstrip("/")
    return f"{base}/media/{str(urls[0]).lstrip('/')}", approx


@router.get("/exercises", response_model=list[ExerciseListItemResponse])
async def list_exercises(
        request: Request,
        q: str | None = Query(default=None),
        type: str | None = Query(default=None),
        equipment: str | None = Query(default=None),
        recent: bool = Query(default=False),
        source: Optional[str] = Query(None), # <--- Принимаем
        session: AsyncSession = Depends(get_db),
        current_user=Depends(get_current_app_user),
):
    actual_user_id = current_user.id if hasattr(current_user, "id") else current_user

    # 1. ПЕРЕДАЕМ source В СЕРВИС:
    items = await ExerciseSearchService.search_exercises(
        session=session,
        user_id=actual_user_id,
        q=q,
        type=type,
        equipment=equipment,
        recent=recent,
        source=source # <--- Передали!
    )

    response_items = []

    for item in items:
        if isinstance(item, dict):
            image_url, image_approx = _thumb_url(
                request, item.get("image_urls"), item.get("image_approx"), item.get("catalog_key")
            )
            response_items.append(
                ExerciseListItemResponse(
                catalog_key=item.get("catalog_key"), tracking_profile=item.get("tracking_profile"),
                    id=item.get("id"),
                    name=item.get("name"),
                    category=item.get("category") or "base",
                    main_muscle_group=item.get("main_muscle_group") or "unknown",
                    secondary_muscle_groups=item.get("secondary_muscle_groups") or [],
                    difficulty=item.get("difficulty") or "beginner",
                    equipment_needed=item.get("equipment_needed") or [],
                    fatigue_tier=item.get("fatigue_tier") or 2,
                    # 2. ВОЗВРАЩАЕМ source ИЗ СЛОВАРЯ
                    source=item.get("source") or "default",
                    image_url=image_url,
                    image_approx=image_approx,
                    preference=item.get("preference"),
                )
            )
        else:
            image_url, image_approx = _thumb_url(
                request, item.image_urls, item.image_approx, getattr(item, "catalog_key", None)
            )
            response_items.append(
                ExerciseListItemResponse(
                catalog_key=getattr(item, "catalog_key", None), tracking_profile=getattr(item, "tracking_profile", None),
                    id=item.id,
                    name=item.name,
                    category=item.category,
                    main_muscle_group=item.main_muscle_group,
                    secondary_muscle_groups=item.secondary_muscle_groups or [],
                    difficulty=item.difficulty,
                    equipment_needed=item.equipment_needed or [],
                    fatigue_tier=item.fatigue_tier,
                    # 2. ВОЗВРАЩАЕМ source ИЗ ОБЪЕКТА БД
                    source=item.source,
                    image_url=image_url,
                    image_approx=image_approx,
                    preference=getattr(item, "_user_preference", None),
                )
            )

    return response_items

@router.get("/exercises/{exercise_id}", response_model=ExerciseDetailResponse)
async def get_exercise_detail(
    exercise_id: int,
    request: Request,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    # Используем безопасный базовый запрос
    stmt = get_base_exercise_query(app_user.id).where(Exercise.id == exercise_id)
    result = await session.execute(stmt)
    exercise = result.scalar_one_or_none()

    if exercise is None:
        raise HTTPException(status_code=404, detail="Exercise not found")

    # Личная заметка текущего пользователя к этому упражнению
    note_row = await session.execute(
        select(UserExerciseNote.note).where(
            UserExerciseNote.app_user_id == app_user.id,
            UserExerciseNote.exercise_id == exercise_id,
        )
    )
    note = note_row.scalar_one_or_none()
    preference = (await session.execute(select(UserExercisePreference.preference).where(
        UserExercisePreference.app_user_id == app_user.id,
        UserExercisePreference.exercise_id == exercise_id,
    ))).scalar_one_or_none()

    # Относительные пути из БД -> абсолютные URL на нашу статику (/media/...).
    # base_url уже включает схему и хост, поэтому host в БД не хардкодим.
    base = str(request.base_url).rstrip("/")
    reviewed = technique_media(getattr(exercise, "catalog_key", None))
    media_paths = reviewed["image_urls"] if reviewed is not None else (exercise.image_urls or [])
    image_urls = [
        f"{base}/media/{path.lstrip('/')}"
        for path in media_paths
    ]

    return ExerciseDetailResponse(
        catalog_key=getattr(exercise, "catalog_key", None), tracking_profile=getattr(exercise, "tracking_profile", None),
        id=exercise.id,
        name=exercise.name,
        category=exercise.category,
        main_muscle_group=exercise.main_muscle_group,
        secondary_muscle_groups=exercise.secondary_muscle_groups or [],
        equipment_needed=exercise.equipment_needed or [],
        difficulty=exercise.difficulty,
        description=exercise.description,
        source=exercise.source,
        video_url=exercise.video_url,
        image_urls=image_urls,
        image_approx=reviewed["image_approx"] if reviewed is not None else bool(exercise.image_approx),
        image_difference_notes=reviewed["image_difference_notes"] if reviewed else None,
        image_difference_note=reviewed["image_difference_note"] if reviewed else None,
        media_revision=reviewed["media_revision"] if reviewed else None,
        media_attribution=reviewed["media_attribution"] if reviewed else None,
        note=note,
        preference=preference,
    )


@router.get("/preferences", response_model=list[ExercisePreferenceResponse])
async def list_exercise_preferences(
    preference: Optional[str] = Query(None, pattern="^(favorite|disliked)$"),
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    stmt = select(UserExercisePreference).where(
        UserExercisePreference.app_user_id == app_user.id,
        UserExercisePreference.exercise_id.is_not(None),
    )
    if preference:
        stmt = stmt.where(UserExercisePreference.preference == preference)
    rows = (await session.execute(stmt.order_by(UserExercisePreference.exercise_name))).scalars().all()
    return [ExercisePreferenceResponse(exercise_id=row.exercise_id, exercise_name=row.exercise_name,
                                       preference=row.preference) for row in rows]


@router.put("/exercises/{exercise_id}/preference", response_model=ExercisePreferenceResponse)
async def set_exercise_preference(
    exercise_id: int,
    payload: ExercisePreferenceRequest,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    exercise = (await session.execute(
        get_base_exercise_query(app_user.id).where(Exercise.id == exercise_id)
    )).scalar_one_or_none()
    if exercise is None:
        raise HTTPException(status_code=404, detail="Exercise not found")
    row = (await session.execute(select(UserExercisePreference).where(
        UserExercisePreference.app_user_id == app_user.id,
        UserExercisePreference.exercise_id == exercise_id,
    ))).scalar_one_or_none()
    if row is None:
        row = UserExercisePreference(app_user_id=app_user.id, exercise_id=exercise_id,
                                     exercise_name=exercise.name, preference=payload.preference)
        session.add(row)
    else:
        row.preference = payload.preference
        row.exercise_name = exercise.name
    await session.commit()
    return ExercisePreferenceResponse(exercise_id=exercise.id, exercise_name=exercise.name,
                                      preference=payload.preference)


@router.delete("/exercises/{exercise_id}/preference", status_code=status.HTTP_204_NO_CONTENT)
async def clear_exercise_preference(
    exercise_id: int,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    row = (await session.execute(select(UserExercisePreference).where(
        UserExercisePreference.app_user_id == app_user.id,
        UserExercisePreference.exercise_id == exercise_id,
    ))).scalar_one_or_none()
    if row is not None:
        await session.delete(row)
        await session.commit()


@router.put("/exercises/{exercise_id}/note", response_model=ExerciseNoteResponse)
async def update_exercise_note(
    exercise_id: int,
    payload: ExerciseNoteRequest,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    # Проверяем, что упражнение доступно пользователю
    exists = await session.execute(
        get_base_exercise_query(app_user.id).where(Exercise.id == exercise_id)
    )
    if exists.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Exercise not found")

    note_text = payload.note.strip()

    existing = await session.execute(
        select(UserExerciseNote).where(
            UserExerciseNote.app_user_id == app_user.id,
            UserExerciseNote.exercise_id == exercise_id,
        )
    )
    row = existing.scalar_one_or_none()

    if row is None:
        row = UserExerciseNote(
            app_user_id=app_user.id,
            exercise_id=exercise_id,
            note=note_text,
        )
        session.add(row)
    else:
        row.note = note_text

    await session.commit()
    return ExerciseNoteResponse(note=note_text)

def _history_set_response(row: WorkoutSessionSet, workout: WorkoutSession) -> ExerciseHistoryWorkoutSetResponse:
    snapshot = row.load_snapshot if isinstance(row.load_snapshot, dict) else None
    session_gym = workout.gym_snapshot if isinstance(workout.gym_snapshot, dict) else None
    gym_name = (snapshot or {}).get("gym_name") or (session_gym or {}).get("name")
    return ExerciseHistoryWorkoutSetResponse(
        id=row.id, set_number=row.set_number, set_type=row.set_type,
        performance_snapshot=row.performance_snapshot, performance_revision=row.performance_revision,
        workout_session_exercise_id=row.workout_session_exercise_id,
        client_uuid=row.client_uuid, warmup_snapshot=row.warmup_snapshot,
        weight=float(row.weight) if row.weight is not None else None,
        reps=row.reps, notes=row.notes, is_completed=row.is_completed,
        parent_set_id=row.parent_set_id, effort_level=row.effort_level,
        load_mode=row.load_mode,
        gym_profile_id=str(row.gym_profile_id) if row.gym_profile_id else None,
        gym_name=gym_name, setup_id=str(row.setup_id) if row.setup_id else None,
        weight_basis=(snapshot or {}).get("weight_basis"), load_snapshot=snapshot,
    )


def _last_circuit_load(row: WorkoutSessionSet) -> float | None:
    fact = row.circuit_fact
    if not fact or fact.get("state") != "performed":
        return None
    for segment in reversed(fact.get("segments") or []):
        if (segment.get("load") or 0) > 0:
            return float(segment["load"])
    return float(fact["load"]) if (fact.get("load") or 0) > 0 else None


@router.get(
    "/exercises/{exercise_id}/history",
    response_model=list[ExerciseHistoryItemResponse],
)
async def get_exercise_history(
    exercise_id: int,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    stmt = (
        select(
            WorkoutSession.id.label("workout_id"),
            WorkoutSession.finished_at,
            WorkoutSession.source,
            WorkoutSessionSet.weight,
            WorkoutSessionSet.reps,
            WorkoutSessionSet.is_completed,
            WorkoutSessionSet.set_type,
            WorkoutSessionSet.performance_snapshot,
        )
        .join(
            WorkoutSessionExercise,
            WorkoutSessionExercise.workout_session_id == WorkoutSession.id,
        )
        .join(
            WorkoutSessionSet,
            WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id,
        )
        .where(
            WorkoutSession.app_user_id == app_user.id,
            WorkoutSession.status == "finished",
            WorkoutSessionExercise.exercise_id == exercise_id,
        )
        .order_by(WorkoutSession.finished_at.desc())
    )

    result = await session.execute(stmt)
    rows = result.all()

    grouped: dict[int, dict] = {}

    for row in rows:
        workout_id = row.workout_id

        if workout_id not in grouped:
            grouped[workout_id] = {
                "workout_id": workout_id,
                "finished_at": row.finished_at,
                "source": row.source,
                "sets_count": 0,
                "total_reps": 0,
                "total_volume": 0.0,
            }

        if row.is_completed and row.set_type != "warmup":
            grouped[workout_id]["sets_count"] += 1
            grouped[workout_id]["total_reps"] += row.reps or 0
            from api.services.exercise_tracking.legacy import legacy_scalar_eligible
            if legacy_scalar_eligible(row.performance_snapshot):
                grouped[workout_id]["total_volume"] += float((row.weight or 0) * (row.reps or 0))

    return [ExerciseHistoryItemResponse(**item) for item in grouped.values()]

@router.get(
    "/exercises/{exercise_id}/history/{workout_id}",
    response_model=ExerciseHistoryWorkoutDetailResponse,
)
async def get_exercise_history_workout_detail(
    exercise_id: int,
    workout_id: int,
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    stmt = (
        select(WorkoutSession)
        .where(
            WorkoutSession.id == workout_id,
            WorkoutSession.app_user_id == app_user.id,
            WorkoutSession.status == "finished",
        )
        .options(
            selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.exercise),
            selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.sets),
        )
    )

    result = await session.execute(stmt)
    workout = result.scalar_one_or_none()

    if workout is None:
        raise HTTPException(status_code=404, detail="Workout not found")

    movements = [item for item in workout.exercises if item.exercise_id == exercise_id]
    if not movements:
        raise HTTPException(
            status_code=404,
            detail="Exercise not found in this workout",
        )

    all_sets = [s for item in movements for s in item.sets]
    completed_sets = [s for s in all_sets if s.is_completed and s.set_type != "warmup"]
    total_reps = sum(s.reps or 0 for s in completed_sets)
    from api.services.exercise_tracking.legacy import legacy_scalar_eligible
    total_volume = sum(float((s.weight or 0) * (s.reps or 0)) for s in completed_sets if legacy_scalar_eligible(s.performance_snapshot))

    return ExerciseHistoryWorkoutDetailResponse(
        workout_id=workout.id,
        finished_at=workout.finished_at,
        source=workout.source,
        exercise_id=movements[0].exercise.id,
        exercise_name=movements[0].exercise.name,
        sets_count=len(completed_sets),
        total_reps=total_reps,
        total_volume=total_volume,
        sets=[_history_set_response(s, workout) for s in all_sets],
        warmup_groups=[{
            "workout_session_exercise_id": item.id, "client_uuid": item.client_uuid,
            "warmup_group": item.warmup_group,
        } for item in movements if item.warmup_group is not None],
    )

@router.get(
    "/exercises/{exercise_id}/last-performance",
    response_model=Optional[ExerciseLastPerformanceResponse],
)
async def get_exercise_last_performance(
    exercise_id: int,
    context_workout_id: Optional[int] = Query(None),
    load_mode: str | None = Query(None),
    gym_profile_id: UUID | None = Query(None),
    setup_id: UUID | None = Query(None),
    weight_basis: str | None = Query(None),
    for_circuit: bool = Query(False),
    session: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    context_workout = None
    if context_workout_id is not None:
        context_workout = (
            await session.execute(
                select(WorkoutSession).where(
                    WorkoutSession.id == context_workout_id,
                    WorkoutSession.app_user_id == app_user.id,
                )
            )
        ).scalar_one_or_none()
        if context_workout is None:
            raise HTTPException(status_code=404, detail="Workout not found")

    stmt = (
        select(WorkoutSession)
        .join(
            WorkoutSessionExercise,
            WorkoutSessionExercise.workout_session_id == WorkoutSession.id,
        )
        .where(
            WorkoutSession.app_user_id == app_user.id,
            WorkoutSession.status == "finished",
            WorkoutSessionExercise.exercise_id == exercise_id,
        )
        .options(
            selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.exercise),
            selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.sets),
        )
        .order_by(WorkoutSession.finished_at.desc())
    )

    # A planned split day must compare against the same day of the split, not
    # simply the most recent workout that happened to contain the exercise.
    if context_workout is not None and context_workout.split_day_id is not None:
        stmt = stmt.where(
            WorkoutSession.split_day_id == context_workout.split_day_id
        )

    requested_key = None
    if load_mode is not None:
        requested_key = load_variant_key(load_mode, gym_profile_id, setup_id,
            {"weight_basis": weight_basis})
        if requested_key is None:
            raise HTTPException(status_code=400, detail="Invalid machine load context")
        matching_set = select(1).select_from(WorkoutSessionSet).where(
            WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id,
            WorkoutSessionSet.is_completed.is_(True),
            WorkoutSessionSet.set_type != "warmup",
            WorkoutSessionSet.load_mode == load_mode,
            WorkoutSessionSet.setup_id == setup_id,
            WorkoutSessionSet.load_snapshot["weight_basis"].as_string() == weight_basis,
        )
        if setup_id is None:
            matching_set = matching_set.where(WorkoutSessionSet.gym_profile_id == gym_profile_id)
        stmt = stmt.where(exists(matching_set))
    # A warmup-only session cannot replace the previous working performance.
    working_set = select(1).select_from(WorkoutSessionSet).where(
        WorkoutSessionSet.workout_session_exercise_id == WorkoutSessionExercise.id,
        WorkoutSessionSet.is_completed.is_(True),
        WorkoutSessionSet.set_type != "warmup",
    )
    if for_circuit:
        fact = WorkoutSessionSet.circuit_fact
        working_set = working_set.where(
            WorkoutSessionSet.set_type == "normal",
            WorkoutSessionSet.parent_set_id.is_(None),
            or_(WorkoutSessionSet.effort_level.is_(None),
                WorkoutSessionSet.effort_level.not_in(("warmup", "warmup_effort"))),
            or_(WorkoutSessionSet.weight > 0,
                (fact["state"].as_string() == "performed") & or_(
                    fact["load"].as_float() > 0,
                    func.jsonb_path_exists(fact, cast("$.segments[*].load ? (@ > 0)", JSONPATH)),
                )),
        )
    stmt = stmt.where(exists(working_set)).limit(1)
    result = await session.execute(stmt)
    workouts = result.scalars().unique().all()
    workout = None
    session_exercise = None
    matching_sets = None
    for candidate in workouts:
        movements = [item for item in candidate.exercises if item.exercise_id == exercise_id]
        if not movements:
            continue
        completed = [s for item in movements for s in item.sets if s.is_completed and s.set_type != "warmup"]
        if requested_key:
            completed = [s for s in completed if load_variant_key(
                s.load_mode, s.gym_profile_id, s.setup_id, s.load_snapshot) == requested_key]
            if not completed:
                continue
        workout, session_exercise, matching_sets = candidate, movements[0], completed
        break

    if workout is None:
        return None

    if session_exercise is None:
        raise HTTPException(status_code=404, detail="Exercise not found in workout")

    completed_sets = matching_sets or []

    sets = [_history_set_response(row, workout) for row in completed_sets]
    if for_circuit:
        for row, data in zip(completed_sets, sets):
            if (load := _last_circuit_load(row)) is not None:
                # A timed position may span several weights. Use its last load as a fallback.
                data.weight = load
                data.reps = None
                data.effort_level = None

    return ExerciseLastPerformanceResponse(
        workout_id=workout.id,
        finished_at=workout.finished_at,
        source=workout.source,
        exercise_id=session_exercise.exercise.id,
        exercise_name=session_exercise.exercise.name,
        sets=sets,
    )

@router.get("/search", response_model=list[ExerciseSearchItem])
async def search_exercises(
    request: Request,
    q: Optional[str] = None,
    muscle_group: Optional[str] = None,
    type: Optional[str] = None,
    equipment: Optional[str] = None,
    recent: bool = False,
    session: AsyncSession = Depends(get_session),
    user: AppUser = Depends(get_current_app_user),
):
    results = await ExerciseSearchService.search_exercises(
        session=session,
        user_id=user.id,
        q=q,
        muscle_group=muscle_group,
        type=type,
        equipment=equipment,
        recent=recent,
    )

    # Сервис отдаёт либо ORM-объекты (без q), либо dict (ветка ExerciseMatcher).
    # Приводим к единой схеме и подставляем абсолютный URL миниатюры.
    items: list[ExerciseSearchItem] = []
    for it in results:
        if isinstance(it, dict):
            image_url, image_approx = _thumb_url(
                request, it.get("image_urls"), it.get("image_approx"), it.get("catalog_key")
            )
            items.append(ExerciseSearchItem(
                catalog_key=it.get("catalog_key"), tracking_profile=it.get("tracking_profile"),
                action=it.get("action"), vector=it.get("vector"), laterality=it.get("laterality"),
                id=it.get("id"),
                name=it.get("name"),
                main_muscle_group=it.get("main_muscle_group") or "unknown",
                secondary_muscle_groups=it.get("secondary_muscle_groups") or [],
                category=it.get("category") or "base",
                fatigue_tier=it.get("fatigue_tier") or 2,
                equipment_needed=it.get("equipment_needed"),
                source=it.get("source") or "default",
                image_url=image_url,
                image_approx=image_approx,
                aliases=it.get("aliases") or [],
                personal_aliases=it.get("personal_aliases") or [],
                preference=it.get("preference"),
            ))
        else:
            image_url, image_approx = _thumb_url(
                request, it.image_urls, it.image_approx, getattr(it, "catalog_key", None)
            )
            items.append(ExerciseSearchItem(
                catalog_key=getattr(it, "catalog_key", None), tracking_profile=getattr(it, "tracking_profile", None),
                action=it.action, vector=it.vector, laterality=it.laterality,
                id=it.id,
                name=it.name,
                main_muscle_group=it.main_muscle_group,
                secondary_muscle_groups=it.secondary_muscle_groups or [],
                category=it.category,
                fatigue_tier=it.fatigue_tier,
                equipment_needed=it.equipment_needed,
                source=it.source,
                image_url=image_url,
                image_approx=image_approx,
                aliases=getattr(it, "aliases", []) or [],
                personal_aliases=getattr(it, "personal_aliases", []) or [],
                preference=getattr(it, "_user_preference", None),
            ))
    return items


# --- GROUPS ---

@router.get("/muscle-groups", response_model=list[MuscleGroupItem])
async def get_muscle_groups(
    type: Optional[str] = None,
    equipment: Optional[str] = None,
    recent: bool = False,
    session: AsyncSession = Depends(get_session),
    user: AppUser = Depends(get_current_app_user),
):
    return await ExerciseSearchService.get_muscle_groups(
        session=session,
        user_id=user.id,
        type=type,
        equipment=equipment,
        recent=recent,
    )


# --- LAST WORKOUT ---

@router.get("/last-for-context", response_model=LastWorkoutResponse)
async def get_last_for_context(
    session: AsyncSession = Depends(get_db),
    app_user=Depends(get_current_app_user),
):
    stmt = (
        select(WorkoutSession)
        .where(
            WorkoutSession.app_user_id == app_user.id,
            WorkoutSession.status == "active",
        )
        .order_by(WorkoutSession.started_at.desc())
        .limit(1)
    )

    result = await session.execute(stmt)
    current_workout = result.scalar_one_or_none()

    if not current_workout:
        return {"exercises": []}

    exercises = await ExerciseSearchService.get_last_workout_for_context(
        session=session,
        user_id=app_user.id,
        current_workout=current_workout,
    )

    return {"exercises": exercises}

@router.get("/{exercise_id}/alternatives", response_model=List[ExerciseAlternativeResponse])
async def get_exercise_alternatives(
    exercise_id: int,
    context_workout_id: int | None = Query(None),
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    from api.services.exercise_tracking.replacements import (replacement_score, replacement_sort_key, replacement_environment, replacement_eligibility)
    target_ex = (await db.execute(get_base_exercise_query(app_user.id).where(Exercise.id == exercise_id))).scalar_one_or_none()
    if target_ex is None:
        raise HTTPException(404, 'Exercise not found')
    workout = None
    if context_workout_id is not None:
        workout = (await db.scalars(select(WorkoutSession).where(WorkoutSession.id == context_workout_id, WorkoutSession.app_user_id == app_user.id))).first()
        if workout is None:
            raise HTTPException(404, 'Workout not found')
    _, settings, gym, setups, bands = await replacement_environment(db, app_user.id, workout)
    preferences = await ExerciseSearchService.preference_map(db, app_user.id)
    pool = (await db.scalars(get_base_exercise_query(app_user.id).where(Exercise.main_muscle_group == target_ex.main_muscle_group, Exercise.id != target_ex.id))).all()
    pool = [e for e in pool if preferences.get(e.id) != 'disliked' and replacement_eligibility(e, settings, gym, setups, bands)[0]]
    alternatives = []
    for e in sorted(pool, key=lambda e: replacement_sort_key(target_ex, e))[:15]:
        score = replacement_score(target_ex, e)
        reasons = [reason for feature, reason in (('action','pattern'),('vector','direction')) if feature in score.matched_features]
        if set(target_ex.equipment_needed or []) & set(e.equipment_needed or []):
            reasons.append('equipment')
        alternatives.append(ExerciseAlternativeResponse(id=e.id, name=e.name, source=e.source,
            exercise_source="user" if e.app_user_id is not None else "global", main_muscle_group=e.main_muscle_group,
            equipment_needed=e.equipment_needed or [], fatigue_tier=e.fatigue_tier or 2,
            secondary_muscle_groups=e.secondary_muscle_groups or [], match_score=score.total,
            match_reasons=reasons, matched_features=list(score.matched_features), tracking_profile=e.tracking_profile,
            action=e.action, vector=e.vector, laterality=e.laterality, preference=preferences.get(e.id)))
    return alternatives


@router.post("/sessions/{session_id}/exercises/{session_ex_id}/replace")
async def replace_session_exercise(
        session_id: int,
        session_ex_id: int,
        payload: ReplaceExerciseRequest,
        db: AsyncSession = Depends(get_db),
        app_user: AppUser = Depends(get_current_app_user),
):
    if payload.contextual is not None:
        from api.services.replacements.service import apply_session_replacement
        request = {**payload.contextual, 'session_id':session_id, 'session_ex_id':session_ex_id}
        if request.get('operation',{}).get('target_exercise_id') != payload.new_exercise_id or payload.update_plan:
            raise HTTPException(409, 'Invalid contextual replacement scope')
        return await apply_session_replacement(db, app_user.id, request)
    workout = (await db.scalars(select(WorkoutSession).where(WorkoutSession.id == session_id, WorkoutSession.app_user_id == app_user.id).with_for_update())).first()
    if workout is None:
        raise HTTPException(404, "Workout not found")
    if workout.status != "active":
        raise HTTPException(409, "Workout is not active")
    # 1. Загружаем текущее упражнение в сессии вместе с его подходами
    query = (
        select(WorkoutSessionExercise)
        .where(
            WorkoutSessionExercise.id == session_ex_id,
            WorkoutSessionExercise.workout_session_id == session_id
        )
        .options(selectinload(WorkoutSessionExercise.sets))
    )
    result = await db.execute(query)
    target_session_ex = result.scalar_one_or_none()

    if not target_session_ex:
        raise HTTPException(status_code=404, detail="Упражнение в сессии не найдено")

    # 2. Проверяем, существует ли новое упражнение в БД
    new_ex = (await db.execute(get_base_exercise_query(app_user.id).where(Exercise.id == payload.new_exercise_id))).scalar_one_or_none()
    if not new_ex:
        raise HTTPException(status_code=404, detail="Новое упражнение не найдено в БД")

    from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility, replacement_prescription
    environment = await replacement_environment(db, app_user.id, workout)
    _, settings, gym, setups, bands = environment
    preferences = await ExerciseSearchService.preference_map(db, app_user.id)
    if preferences.get(new_ex.id) == 'disliked' or not replacement_eligibility(new_ex, settings, gym, setups, bands)[0]:
        raise HTTPException(400, 'Replacement is unavailable')

    # === Защита от дубликатов ===
    duplicate_check = await db.execute(
        select(WorkoutSessionExercise).where(
            WorkoutSessionExercise.workout_session_id == session_id,
            WorkoutSessionExercise.exercise_id == payload.new_exercise_id
        )
    )
    if duplicate_check.scalars().first():
        raise HTTPException(
            status_code=400,
            detail="Это упражнение уже добавлено в текущую тренировку"
        )

    # Запоминаем исходное упражнение ДО подмены — понадобится для замены в плане.
    old_exercise_id = target_session_ex.exercise_id
    all_sets = sorted(target_session_ex.sets, key=lambda s: s.set_number)

    # ==========================================
    # ЛОГИКА ЗАМЕНЫ В СЕССИИ
    # ==========================================
    if not all_sets:
        target_session_ex.exercise_id = payload.new_exercise_id
        replacement_row = target_session_ex
        session_mode = "full_replace"
        session_status = "replaced"
    else:
        # Есть подходы -> старое упражнение остаётся с его подходами как реальная
        # проделанная работа, новое упражнение добавляем сразу следом с пустыми подходами.
        #
        # Освобождаем слот target.order_index + 1 сдвигом последующих упражнений на +1.
        # Прямой "order_index + 1" одним UPDATE нарушает уникальный индекс
        # (workout_session_id, order_index) — строка 2->3 пишется, пока 3 ещё занята.
        # Поэтому сдвигаем через временное большое смещение: каждый UPDATE оставляет
        # БД в бесконфликтном состоянии.
        target_order = target_session_ex.order_index
        OFFSET = 1_000_000

        # 1. Уводим последующие в высокий диапазон (коллизий с 1..N нет).
        await db.execute(
            update(WorkoutSessionExercise)
            .where(
                WorkoutSessionExercise.workout_session_id == session_id,
                WorkoutSessionExercise.order_index > target_order,
            )
            .values(order_index=WorkoutSessionExercise.order_index + OFFSET)
        )

        new_session_ex = WorkoutSessionExercise(
            workout_session_id=session_id,
            exercise_id=payload.new_exercise_id,
            order_index=target_order + 1,
            superset_group=target_session_ex.superset_group,  # Копируем ID суперсета!
            target_sets=target_session_ex.target_sets,
            notes=None,
        )
        db.add(new_session_ex)
        await db.flush()

        # 3. Возвращаем последующие обратно, теперь они встают за новым (target+2, ...).
        await db.execute(
            update(WorkoutSessionExercise)
            .where(
                WorkoutSessionExercise.workout_session_id == session_id,
                WorkoutSessionExercise.order_index > OFFSET,
            )
            .values(order_index=WorkoutSessionExercise.order_index - (OFFSET - 1))
        )

        replacement_row = new_session_ex
        session_mode = "keep_and_add"
        session_status = "added"

    replacement_row.exercise = new_ex
    await replacement_prescription(db, replacement_row, workout, app_user.id, environment)

    # ==========================================
    # ЗАМЕНА В ПЛАНЕ (опционально)
    # ==========================================
    plan_updated = False
    if payload.update_plan:
        workout = await db.get(WorkoutSession, session_id)
        if workout and workout.plan_id:
            plan_ex_result = await db.execute(
                select(WorkoutPlanExercise)
                .where(WorkoutPlanExercise.plan_id == workout.plan_id)
                .order_by(WorkoutPlanExercise.order_index)
            )
            plan_exercises = list(plan_ex_result.scalars().all())

            # Не дублируем: пропускаем, если новое упражнение уже есть в плане.
            already_in_plan = any(
                pe.exercise_id == payload.new_exercise_id for pe in plan_exercises
            )
            matching_slots = [pe for pe in plan_exercises if pe.exercise_id == old_exercise_id]
            old_plan_ex = next((pe for pe in matching_slots if pe.id == target_session_ex.source_plan_exercise_id), None)
            if target_session_ex.source_plan_exercise_id is None and len(matching_slots) == 1:
                old_plan_ex = matching_slots[0]
            if old_plan_ex and not already_in_plan:
                old_plan_ex.exercise_id = payload.new_exercise_id
                old_plan_ex.tracking_prescription = replacement_row.tracking_defaults
                for field in ('load_mode','setup_id','load_snapshot','override_reps','override_rir'):
                    setattr(old_plan_ex, field, None)
                plan_updated = True

    from api.services.analytics.state import mark_dirty
    await mark_dirty(db, app_user.id)
    await db.commit()
    return {"status": session_status, "mode": session_mode, "plan_updated": plan_updated}


@router.post("/exercises/classify", response_model=ExerciseClassifyResponse)
async def classify_exercise(
    payload: ExerciseClassifyRequest,
    app_user: AppUser = Depends(get_current_app_user),
):
    """Авто-заполнение: по названию предлагает мышцы/вторичные/оборудование.
    kNN по мультиязычным эмбеддингам с фолбэком на разбор названия."""
    from api.services import exercise_classifier

    # classify() синхронный, и первый вызов может занять секунды (ленивая
    # загрузка модели). Прямой вызов из async-эндпоинта заморозил бы event-loop
    # целиком — то есть один пользователь подвесил бы приложение всем.
    result = await run_in_threadpool(exercise_classifier.classify, payload.name)
    return ExerciseClassifyResponse(**result)


@router.post("/exercises", response_model=ExerciseSearchItem, status_code=status.HTTP_201_CREATED)
async def create_custom_exercise(
        payload: CustomExerciseCreate,
        db: AsyncSession = Depends(get_db),
        current_app_user=Depends(get_current_app_user)
):
    # 0. Идемпотентность offline-повтора: если упражнение с этим client_uuid уже
    # создано — возвращаем его, а не 409/дубль.
    if getattr(payload, "client_uuid", None):
        existing = (await db.execute(
            select(Exercise).where(
                Exercise.app_user_id == current_app_user.id,
                Exercise.client_uuid == payload.client_uuid,
            )
        )).scalar_one_or_none()
        if existing:
            return existing

    if payload.tracking_profile is not None:
        from api.services.exercise_tracking.config import enabled
        from api.services.exercise_tracking.writes import require_tracking_creation
        # Unseen UUIDs may be queued offline. Acceptance survives creation rollback.
        if not (payload.client_uuid and enabled('P111_ACCEPT_TRACKING_V1')):
            require_tracking_creation()

    # 1. Защита от дубликатов
    duplicate_stmt = select(Exercise).where(
        func.lower(Exercise.name) == payload.name.lower(),
        Exercise.app_user_id == current_app_user.id
    )
    duplicate_result = await db.execute(duplicate_stmt)
    if duplicate_result.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Упражнение с таким названием уже существует в вашем списке."
        )

    # === УМНАЯ КЛАССИФИКАЦИЯ ===

    # 1. Категория (Базовое / Изолирующее)
    has_secondary = bool(payload.secondary_muscle_groups and len(payload.secondary_muscle_groups) > 0)
    category_calc = "Базовое" if has_secondary else "Изолирующее"

    # 2. Сложность (на основе уровня пользователя)
    # Предполагаем, что у юзера есть поле experience_level (beginner, intermediate, advanced)
    user_level = getattr(current_app_user, "experience_level", "intermediate")
    if not user_level:
        user_level = "intermediate"

    difficulty_map = {
        "beginner": "Начинающий",
        "intermediate": "Средний",
        "advanced": "Сложный"
    }
    difficulty_calc = difficulty_map.get(user_level.lower(), "Средний")

    # 3. Fatigue Tier
    fatigue_tier_calc = calculate_fatigue_tier(
        category=category_calc,
        main_muscle=payload.main_muscle_group,
        secondary_muscles=payload.secondary_muscle_groups or [],
        equipment=payload.equipment_needed or []
    )

    # 4. Теги (Паттерны движения)
    tags = HeuristicsEngine.classify_exercise(payload.name, payload.main_muscle_group)

    # === СОЗДАНИЕ ОБЪЕКТА ===
    new_exercise = Exercise(
        tracking_profile=(payload.tracking_profile.model_copy(update={'source': 'user_confirmed'}).model_dump(mode='json')
                          if payload.tracking_profile is not None else None),
        name=payload.name,
        source="custom",
        client_uuid=getattr(payload, "client_uuid", None),
        app_user_id=current_app_user.id,
        category=category_calc,
        main_muscle_group=payload.main_muscle_group,
        secondary_muscle_groups=payload.secondary_muscle_groups or [],
        equipment_needed=payload.equipment_needed or [],
        description=payload.description,

        # Новые расчетные поля:
        difficulty=difficulty_calc,
        fatigue_tier=fatigue_tier_calc,

        # Распаковываем Enum в строки (используй .value или .name в зависимости от структуры твоего Enum)
        action=tags["action"].name if hasattr(tags["action"], "name") else str(tags["action"]),
        vector=tags["vector"].name if hasattr(tags["vector"], "name") else str(tags["vector"]),
        laterality=tags["laterality"].name if hasattr(tags["laterality"], "name") else str(tags["laterality"])
    )

    db.add(new_exercise)
    await db.commit()
    await db.refresh(new_exercise)

    return new_exercise

from api.schemas.replacements import ReplacePlanSlotRequest
from api.schemas.plan_replacement import PlanReplacementResult

@router.post('/exercises/replacements/plan-slot', response_model=PlanReplacementResult)
async def replace_future_plan_slot(payload: ReplacePlanSlotRequest,
    db: AsyncSession = Depends(get_db), app_user: AppUser = Depends(get_current_app_user)):
    from api.services.replacements.plan_slot import replace_plan_slot
    return await replace_plan_slot(db, app_user.id, **payload.model_dump())
