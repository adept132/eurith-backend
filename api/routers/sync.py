from __future__ import annotations
from api.services.exercise_tracking.writes import apply_tracking_payload, apply_tracking_defaults, validate_tracking_defaults_owner
from api.services.execution_state import merge_mode, merge_exercise, retire_slots
from api.services.circuit_storage import apply_circuit_set, validate_circuit_session

from api.services.analytics.writes import apply_field, apply_set_context, apply_session_context, fingerprint, json_value
from api.services.analytics.state import mark_dirty
from datetime import datetime, timedelta, timezone
from copy import deepcopy

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import exists, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.deps import get_db
from api.schemas.sync import (
    SyncChangesResponse,
    SyncConflictResponse,
    SyncObservationsRequest,
    SyncObservationsResponse,
    SyncTombstoneItem,
    SyncWorkoutResponse,
    SyncWorkoutSnapshot,
)
from api.schemas.workouts import WorkoutSessionDetailResponse
from api.schemas.warmups import snapshot_json, validate_warmup_rows
from api.services.workout_tombstones import child_was_deleted, record_child_deletion
from api.services.anomaly_stats import review_set, anomaly_inputs
from api.services.app_user_service import get_current_app_user
from api.services.models import (
    AppUser,
    AppUserProfile,
    GymProfile,
    SyncTombstone,
    UserExerciseProgressionState,
    WorkoutSession,
    WorkoutRoutine,
    WorkoutSessionExercise,
    WorkoutSessionSet,
    WorkoutPlan,
)
from api.services.notification_service import create_notification
from api.services.progression import repository as progression_repo
from api.services.progression.engine import plan_exercise
from api.services.progression.records_repository import rebuild_records
from api.services.progression.resolve import override_for
from api.services.readiness import repository as readiness_repo
from api.services.readiness.types import CheckinSignals
from api.services.workout_set_context import CONTEXT_KEYS, resolve_set_context
from api.services.workout_lifecycle import apply_snapshot
from api.services.active_workout_guard import ActiveWorkoutExists, ensure_no_other_active_workout

router = APIRouter(tags=["sync"])

# Глубина первой (безкурсорной) выгрузки на новом устройстве.
INITIAL_PULL_WINDOW = timedelta(days=30)


def _detail_options():
    return (
        selectinload(WorkoutSession.exercises).selectinload(
            WorkoutSessionExercise.exercise
        ),
        selectinload(WorkoutSession.exercises).selectinload(
            WorkoutSessionExercise.sets
        ),
    )


async def _load_detail(db: AsyncSession, workout_id: int) -> WorkoutSession:
    """Перечитать полное серверное представление тренировки.

    expunge_all() обязателен: иначе select вернёт объекты из identity map,
    созданные/изменённые выше, у которых связи не прогружены — и Pydantic уйдёт
    в lazy-load уже вне greenlet-контекста (MissingGreenlet).
    """
    db.expunge_all()
    return (
        await db.execute(
            select(WorkoutSession)
            .where(WorkoutSession.id == workout_id)
            .options(*_detail_options())
        )
    ).scalar_one()


@router.post("/sync/workouts", response_model=SyncWorkoutResponse)
async def sync_workout(
    payload: SyncWorkoutSnapshot,
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    """Идемпотентный upsert полного снимка тренировки по client_uuid.

    Клиент-авторитетный (LWW) с оптимистичной блокировкой: если снимок основан на
    устаревшей версии (base_version != текущей sync_version), возвращаем 409 с
    актуальным состоянием — клиент сливает его со своим и повторяет пуш.

    Упражнения и подходы сопоставляются по client_uuid; удаляются ТОЛЬКО по
    явному флагу deleted. Отсутствие сущности в снимке удалением не считается:
    после merge клиент может прислать частичный набор, и молчаливое удаление
    «недостающего» уничтожило бы данные другого устройства.

    Повторная отправка того же снимка не создаёт дублей: конкурентные пуши одной
    тренировки сериализуются advisory-локом, а уникальные индексы по client_uuid
    (см. init_db) остаются жёсткой гарантией.
    """
    app_user_id = app_user.id
    try:
        return await _apply_snapshot(db, app_user_id, payload)
    except HTTPException:
        await db.rollback()
        raise
    except IntegrityError:
        # Гонка проскочила мимо advisory-лока (например, запросы ушли в разные
        # соединения через внешний пулер). Уникальный индекс отработал — второй
        # проход уже найдёт строку, созданную конкурентом, и обновит её.
        await db.rollback()
        return await _apply_snapshot(db, app_user_id, payload)


async def _apply_snapshot(
    db: AsyncSession,
    app_user_id: int,
    payload: SyncWorkoutSnapshot,
) -> SyncWorkoutResponse:
    # 0. Сериализуем конкурентные синки ОДНОЙ тренировки: лок держится до конца
    # транзакции, поэтому второй пуш дождётся коммита первого и увидит его строку
    # вместо того, чтобы вставить дубль.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"{app_user_id}:{payload.client_uuid}"},
    )

    # 1. Существующая тренировка этого пользователя по client_uuid.
    existing_stmt = (
        select(WorkoutSession).with_for_update()
        .where(
            WorkoutSession.app_user_id == app_user_id,
            WorkoutSession.client_uuid == payload.client_uuid,
        )
        .options(
            selectinload(WorkoutSession.exercises).selectinload(
                WorkoutSessionExercise.sets
            )
        )
    )
    workout = (await db.execute(existing_stmt)).scalars().first()

    # Адаптация: тренировка создана ранее без client_uuid — матчим по server_id
    # и проставляем client_uuid, чтобы дальнейшие синки шли по нему без дублей.
    if workout is None and payload.server_id is not None:
        adopt_stmt = (
            select(WorkoutSession).with_for_update()
            .where(
                WorkoutSession.app_user_id == app_user_id,
                WorkoutSession.id == payload.server_id,
            )
            .options(
                selectinload(WorkoutSession.exercises).selectinload(
                    WorkoutSessionExercise.sets
                )
            )
        )
        workout = (await db.execute(adopt_stmt)).scalars().first()
        if workout is not None:
            workout.client_uuid = payload.client_uuid

    if payload.server_id is not None and (workout is None or workout.id != payload.server_id):
        foreign = await db.scalar(select(WorkoutSession.id).where(WorkoutSession.id == payload.server_id))
        if foreign is not None:
            raise HTTPException(404, 'Workout not found')
    was_finished = workout is not None and workout.status == 'finished'
    if was_finished:
        intent = payload.analytics_mass_intent
        mass = (workout.analytics_snapshot or {}).get('body_mass') or {}
        changed_intent = intent is not None and not (
            mass.get('measurement_client_uuid') == intent.client_uuid
            and mass.get('weight_kg') == intent.weight_kg
            and mass.get('measured_on') == intent.measured_on.isoformat())
        incoming = json_value(payload.analytics_snapshot)
        if not changed_intent and intent is not None and incoming and incoming.get('body_mass'):
            body = incoming['body_mass']
            if body['weight_kg'] == intent.weight_kg and body['measured_on'] == intent.measured_on.isoformat():
                incoming['body_mass'] = deepcopy(mass)
        changed_context = ('analytics_snapshot' in payload.model_fields_set
                           and incoming != workout.analytics_snapshot)
        if changed_context or changed_intent:
            raise HTTPException(409, {'error': 'history_revision_required'})

    # 2. Проверка версии ДО любых мутаций. base_version=None означает «клиент эту
    # тренировку ещё не синхронизировал» — проверять нечего.
    if (
        workout is not None
        and payload.base_version is not None
        and (workout.sync_version or 0) != payload.base_version
    ):
        current_version = workout.sync_version or 0
        workout_id = workout.id
        await db.rollback()  # снимаем advisory-лок, ничего не записав
        detail = await _load_detail(db, workout_id)
        await create_notification(
            db,
            app_user_id=app_user_id,
            event_type="sync_conflict",
            entity_type="workout",
            entity_id=workout_id,
            title="Нужно проверить синхронизацию",
            body="Тренировка была изменена на другом устройстве.",
            payload={
                "route": "/workout",
                "workoutId": workout_id,
                "serverVersion": current_version,
            },
            dedupe_key=f"sync_conflict:{workout_id}:{current_version}",
        )
        await db.commit()
        conflict = SyncConflictResponse(
            sync_version=current_version,
            workout=WorkoutSessionDetailResponse.model_validate(detail),
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=conflict.model_dump(mode="json"),
        )

    if workout is None:
        identities = [SyncTombstone.client_uuid == payload.client_uuid]
        if payload.server_id is not None:
            identities.append(SyncTombstone.server_id == payload.server_id)
        deleted_before = await db.scalar(select(SyncTombstone.id).where(
            SyncTombstone.app_user_id == app_user_id,
            SyncTombstone.entity_type == "workout",
            or_(*identities),
        ).limit(1))
        if deleted_before:
            return SyncWorkoutResponse(deleted=True, id_map={}, sync_version=0, workout=None)

    # 3. Удаление тренировки (tombstone).
    if payload.deleted:
        if workout is not None:
            # Надгробие — чтобы удаление доехало до других устройств через
            # GET /sync/changes: хард-delete сам по себе следа не оставляет.
            db.add(
                SyncTombstone(
                    app_user_id=app_user_id,
                    entity_type="workout",
                    client_uuid=payload.client_uuid,
                    server_id=workout.id,
                )
            )
            await db.delete(workout)
            await mark_dirty(db, app_user_id)
            await db.commit()
        return SyncWorkoutResponse(deleted=True, id_map={}, sync_version=0, workout=None)

    before_analytics = await fingerprint(db, workout.id) if workout is not None else None
    is_new = workout is None
    if payload.status in ("active", "paused"):
        try:
            await ensure_no_other_active_workout(
                db,
                app_user_id,
                exclude_workout_id=workout.id if workout is not None else None,
            )
        except ActiveWorkoutExists as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Active workout already exists",
            ) from exc
    if is_new:
        workout = WorkoutSession(
            app_user_id=app_user_id,
            client_uuid=payload.client_uuid,
            status="active",
            paused_duration_seconds=0,
        )
        db.add(workout)

    if payload.plan_id is not None and (
        is_new or workout.plan_id != payload.plan_id
    ):
        plan_exists = await db.scalar(
            select(
                exists().where(
                    WorkoutPlan.id == payload.plan_id,
                    WorkoutPlan.app_user_id == app_user_id,
                    WorkoutPlan.is_archived.is_(False),
                )
            )
        )
        if not plan_exists:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"error": "invalid_plan_id"},
            )

    # 4. Скалярные поля (клиент-авторитетно).
    had_circuit_attempts = bool(workout.circuit_attempts)
    if "circuit_blocks" in payload.model_fields_set:
        workout.circuit_blocks = [block.model_dump(mode="json") for block in payload.circuit_blocks or []]
    if "circuit_attempts" in payload.model_fields_set:
        previous_attempts = {item["attempt_id"]: item for item in workout.circuit_attempts or []}
        incoming_attempts = [attempt.model_dump(mode="json") for attempt in payload.circuit_attempts or []]
        stages = {'running': 0, 'awaiting_result': 1, 'saved': 2}
        for attempt in incoming_attempts:
            previous = previous_attempts.get(attempt["attempt_id"])
            if previous and any(previous.get(key) != attempt.get(key) for key in (
                "block", "member_bindings", "started_at", "deadline_at",
            )):
                raise HTTPException(422, detail="started circuit assignment is immutable")
            if previous and (stages[attempt["status"]] < stages[previous["status"]]
                             or (previous.get("stopped_at") and any(previous[key] != attempt[key] for key in ("stop_reason", "stopped_at")))):
                raise HTTPException(409, detail={"error": "circuit_attempt_state_conflict"})
        workout.circuit_attempts = incoming_attempts

    if payload.execution_state is not None:
        workout.execution_state = merge_mode(workout.execution_state, payload.execution_state.model_dump(mode="json"))
    workout.source = payload.source
    workout.split_day_id = payload.split_day_id
    workout.plan_id = payload.plan_id
    if payload.routine_id is not None:
        routine_exists = await db.scalar(
            select(
                exists().where(
                    WorkoutRoutine.id == payload.routine_id,
                    WorkoutRoutine.app_user_id == app_user_id,
                )
            )
        )
        if not routine_exists:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail={"error": "invalid_routine_id"},
            )
    workout.routine_id = payload.routine_id
    workout.notes = payload.notes
    # sRPE проставляется клиентом отдельно от остальных скалярных полей: стампим
    # session_rpe_at только когда значение реально пришло и отличается от
    # сохранённого, чтобы не тереть метку времени повторной синхронизацией.
    if payload.session_rpe is not None and workout.session_rpe != payload.session_rpe:
        workout.session_rpe = payload.session_rpe
        workout.session_rpe_at = datetime.now(timezone.utc)
    workout.volume_targets = payload.volume_targets
    gym_changed = False
    if "gym_profile_id" in payload.model_fields_set:
        gym_changed = payload.gym_profile_id != workout.gym_profile_id
        if gym_changed and payload.gym_profile_id is not None:
            gym = await db.get(GymProfile, payload.gym_profile_id)
            if gym is None or gym.app_user_id != app_user_id or gym.deleted_at is not None:
                raise HTTPException(status_code=400, detail="Gym profile is unavailable")
        workout.gym_profile_id = payload.gym_profile_id
        if gym_changed and "gym_snapshot" not in payload.model_fields_set:
            workout.gym_snapshot = None if payload.gym_profile_id is None else {
                "id": str(gym.id), "name": gym.name, "revision": gym.revision,
                "equipment": deepcopy(gym.equipment), "bars": deepcopy(gym.bars),
                "discs": deepcopy(gym.discs), "steps": deepcopy(gym.steps),
            }
    if "gym_snapshot" in payload.model_fields_set:
        workout.gym_snapshot = deepcopy(payload.gym_snapshot)
    if 'band_availability_overrides' in payload.model_fields_set:
        from api.services.bands import validate_overrides
        await validate_overrides(db, app_user_id, payload.band_availability_overrides)
        workout.band_availability_overrides = {str(k): v for k, v in payload.band_availability_overrides.items()}
    workout.started_at = payload.started_at
    apply_snapshot(
        workout,
        status=payload.status,
        paused_at=payload.paused_at,
        paused_duration_seconds=payload.paused_duration_seconds,
        finished_at=payload.finished_at,
        now=datetime.now(timezone.utc),
    )
    await db.flush()

    id_map: dict[str, int] = {payload.client_uuid: workout.id}

    # У НОВОЙ тренировки связей нет — обращаться к workout.exercises нельзя:
    # в async-режиме это ленивая загрузка вне greenlet-контекста (MissingGreenlet).
    # У существующей связи уже подтянуты selectinload'ом выше.
    loaded_exercises = [] if is_new else list(workout.exercises)

    from api.services.replacements.service import validate_replacement_journal
    validated_replacements = await validate_replacement_journal(db, app_user_id, workout, payload, loaded_exercises)

    existing_exercises = {
        e.client_uuid: e for e in loaded_exercises if e.client_uuid is not None
    }
    existing_exercises_by_id = {e.id: e for e in loaded_exercises}
    touched_exercise_ids: set[int] = set()

    # A deployed database has a UNIQUE(workout_session_id, order_index) index.
    # The client sends active exercises before deletion tombstones. After deleting
    # an exercise it compacts the remaining order indices, so assigning the new
    # position before the tombstone is flushed collides with the old occupant.
    # Swapping two existing exercises has the same intermediate collision.
    # Normalize duplicate client positions and, only when a slot is occupied by
    # another row, park existing rows above every requested position first.
    active_order = sorted(
        enumerate(ex for ex in payload.exercises if not ex.deleted),
        key=lambda item: (item[1].order_index, item[0]),
    )
    target_order_by_snapshot: dict[int, int] = {}
    next_order = 0
    for _, ex_snap in active_order:
        target_order = max(ex_snap.order_index, next_order)
        target_order_by_snapshot[id(ex_snap)] = target_order
        next_order = target_order + 1

    current_by_order = {e.order_index: e for e in loaded_exercises}

    def _existing_exercise(ex_snap):
        return existing_exercises.get(ex_snap.client_uuid) or (
            existing_exercises_by_id.get(ex_snap.server_id)
            if ex_snap.server_id is not None else None
        )

    needs_order_staging = any(
        (occupant := current_by_order.get(target_order_by_snapshot[id(ex_snap)]))
        is not None and occupant is not _existing_exercise(ex_snap)
        for _, ex_snap in active_order
    )
    original_order_by_id = {e.id: e.order_index for e in loaded_exercises}
    staged_existing_ids: set[int] = set()
    staging_base = max(
        [*original_order_by_id.values(), *target_order_by_snapshot.values(), -1]
    ) + 1
    if needs_order_staging:
        for offset, exercise in enumerate(sorted(loaded_exercises, key=lambda e: e.id)):
            exercise.order_index = staging_base + offset
        await db.flush()

    for ex_snap in payload.exercises:
        exercise = existing_exercises.get(ex_snap.client_uuid)
        ex_is_new = False
        if exercise is None and ex_snap.server_id is not None:
            exercise = existing_exercises_by_id.get(ex_snap.server_id)
            if exercise is not None:
                exercise.client_uuid = ex_snap.client_uuid

        if exercise is not None:
            staged_existing_ids.add(exercise.id)

        if await child_was_deleted(db, workout, "workout_exercise", ex_snap.client_uuid, ex_snap.server_id):
            continue
        if ex_snap.deleted:
            await record_child_deletion(db, workout, "workout_exercise", ex_snap.client_uuid,
                                        exercise.id if exercise is not None else ex_snap.server_id)
            if exercise is not None:
                touched_exercise_ids.add(exercise.id)
                await db.delete(exercise)
            continue

        if exercise is None:
            exercise = WorkoutSessionExercise(
                workout_session_id=workout.id,
                client_uuid=ex_snap.client_uuid,
            )
            db.add(exercise)
            ex_is_new = True

        if ex_snap.server_id is not None and ex_snap.server_id != exercise.id:
            with db.no_autoflush:
                linked = await db.scalar(select(WorkoutSessionExercise.id).where(WorkoutSessionExercise.id == ex_snap.server_id))
            if linked is not None:
                raise HTTPException(404, 'Workout exercise not found')
        exercise_changed = not ex_is_new and exercise.exercise_id != ex_snap.exercise_id
        replacement = validated_replacements.get(ex_snap.client_uuid)
        assignment_changed = replacement is not None and replacement['assignment_revision'] > ((exercise.replacement_context or {}).get('assignment_revision',0) if not ex_is_new else 0)
        if assignment_changed and not ex_is_new and exercise.sets:
            from api.services.replacements.service import factual, row_dict
            if any(factual(row_dict(s)) for s in exercise.sets):
                raise HTTPException(409, 'Cannot reassign recorded facts')
            for technical_set in list(exercise.sets):
                await record_child_deletion(db, workout, 'workout_set', technical_set.client_uuid, technical_set.id)
                await db.delete(technical_set)
            exercise.sets = []
            await db.flush()
        if (exercise_changed or assignment_changed) and not ex_is_new and exercise.sets:
            raise HTTPException(
                status_code=400,
                detail="Cannot reassign an exercise with recorded sets",
            )

        if exercise_changed or assignment_changed:
            # This row has no facts. A new identity gets a fresh assignment;
            # write-once still governs the unchanged identity everywhere else.
            for field in ('prescription','live_prescription','tracking_defaults','analytics_load_defaults','active_load_mode','active_setup_id','warmup_group'):
                setattr(exercise, field, None)
        if replacement is not None:
            exercise.replacement_context = replacement
        if ex_snap.source_plan_exercise_id is not None:
            if not ex_is_new and exercise.source_plan_exercise_id not in (None, ex_snap.source_plan_exercise_id):
                raise HTTPException(409, 'Plan provenance changed')
            exercise.source_plan_exercise_id = ex_snap.source_plan_exercise_id
        if 'skip_remaining' in ex_snap.model_fields_set:
            exercise.skip_remaining = ex_snap.skip_remaining
        if ex_snap.execution_state is not None:
            state = ex_snap.execution_state.model_dump(mode='json')
            if state['exercise_id'] != ex_snap.exercise_id:
                raise HTTPException(422, 'Execution state belongs to another exercise')
            deleted_uuids = {str(row.client_uuid) for row in ex_snap.sets if row.deleted}
            with db.no_autoflush:
                deleted_uuids.update(str(uuid) for uuid in (await db.scalars(select(SyncTombstone.client_uuid).where(
                    SyncTombstone.app_user_id == app_user_id, SyncTombstone.workout_session_id == workout.id,
                    SyncTombstone.entity_type == 'workout_set', SyncTombstone.client_uuid.is_not(None),
                ))).all())
            state = retire_slots(merge_exercise(exercise.execution_state, state, ex_snap.exercise_id), deleted_uuids)
            own_sets = ({str(row.client_uuid) for row in exercise.sets} | {
                str(row.client_uuid) for row in ex_snap.sets if not row.deleted
            }) - deleted_uuids
            if any(slot['set_client_uuid'] not in own_sets for slot in state['slots'].values() if slot['state'] == 'draft'):
                raise HTTPException(422, 'Execution slot references a foreign or missing set')
            exercise.execution_state = state
        elif exercise.exercise_id != ex_snap.exercise_id:
            exercise.execution_state = None
        exercise.exercise_id = ex_snap.exercise_id
        exercise.order_index = target_order_by_snapshot[id(ex_snap)]
        exercise.superset_group = ex_snap.superset_group
        exercise.notes = ex_snap.notes
        exercise.recommended_rir = ex_snap.recommended_rir
        exercise.recommended_weight = ex_snap.recommended_weight
        exercise.recommended_rep_min = ex_snap.recommended_rep_min
        exercise.recommended_rep_max = ex_snap.recommended_rep_max
        exercise.target_sets = ex_snap.target_sets
        if (was_finished and 'analytics_load_defaults' in ex_snap.model_fields_set
                and json_value(ex_snap.analytics_load_defaults) != exercise.analytics_load_defaults):
            raise HTTPException(409, {'error': 'history_revision_required'})
        apply_field(exercise, ex_snap, "analytics_load_defaults")
        await validate_tracking_defaults_owner(db, ex_snap.tracking_defaults, exercise.exercise_id, app_user_id)
        apply_tracking_defaults(exercise, ex_snap, sync=True)
        if "warmup_group" in ex_snap.model_fields_set:
            exercise.warmup_group = snapshot_json(ex_snap.warmup_group)
        previous_mode = exercise.active_load_mode
        previous_setup_id = exercise.active_setup_id
        if "active_load_mode" in ex_snap.model_fields_set:
            exercise.active_load_mode = ex_snap.active_load_mode
            if previous_mode != exercise.active_load_mode and "active_setup_id" not in ex_snap.model_fields_set:
                exercise.active_setup_id = None
        if "active_setup_id" in ex_snap.model_fields_set:
            exercise.active_setup_id = ex_snap.active_setup_id
        # Write-once: серверное предписание — то, что пользователь уже видел.
        # Клиентское принимаем только когда своего нет (упражнение добавлено
        # офлайн и предписание пришло из локального кэша). ex_snap.prescription
        # уже прошёл валидацию SyncPrescriptionSnapshot на границе (P0-06 C3) —
        # в JSONB кладём готовый dict через model_dump, а не сырой payload.
        if not exercise.prescription and ex_snap.prescription:
            exercise.prescription = ex_snap.prescription.model_dump(mode="json")
        # P0-11: живая цель перезаписывается всегда — она производная и
        # обязана отражать последний известный факт. Ветка `if not ...`,
        # что стоит выше у prescription, здесь была бы багом: цель
        # первого подхода застыла бы навсегда.
        if ex_snap.live_prescription:
            exercise.live_prescription = ex_snap.live_prescription.model_dump(mode="json")
        await db.flush()
        if workout.source == 'free' and workout.status == 'active' and not exercise_changed and not assignment_changed and replacement is None:
            # Never assign a new target behind a recorded/pending row. A fresh
            # empty addition may have only a partial offline history (no_basis).
            if not ex_snap.sets and (ex_is_new or not exercise.sets):
                from api.services.models import Exercise
                from api.services.exercise_utils import get_base_exercise_query
                from api.services.exercise_tracking.free_workout import enrich_free_prescription
                catalog = (await db.execute(get_base_exercise_query(app_user_id).where(Exercise.id == exercise.exercise_id))).scalar_one_or_none()
                if catalog is None:
                    raise HTTPException(404, 'Exercise not found')
                exercise.exercise = catalog
                await enrich_free_prescription(db, exercise, workout, app_user_id)
        if exercise_changed and replacement is None:
            from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility, replacement_prescription
            from api.services.models import Exercise
            from api.services.exercise_utils import get_base_exercise_query
            new_exercise = (await db.execute(get_base_exercise_query(app_user_id).where(Exercise.id == exercise.exercise_id))).scalar_one_or_none()
            environment = await replacement_environment(db, app_user_id, workout)
            _, settings, gym, setups, bands = environment
            from api.services.exercise_search_service import ExerciseSearchService
            preferences = await ExerciseSearchService.preference_map(db, app_user_id)
            if preferences.get(exercise.exercise_id) == 'disliked' or new_exercise is None or not replacement_eligibility(new_exercise, settings, gym, setups, bands)[0]:
                raise HTTPException(400, 'Replacement is unavailable')
            exercise.exercise = new_exercise
            await replacement_prescription(db, exercise, workout, app_user_id, environment)
        if (exercise.active_load_mode != previous_mode
                or exercise.active_setup_id != previous_setup_id
                or exercise_changed or gym_changed):
            try:
                await resolve_set_context(
                    db, app_user_id, exercise, mode=exercise.active_load_mode,
                    gym_id=workout.gym_profile_id, setup_id=exercise.active_setup_id,
                )
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
        id_map[ex_snap.client_uuid] = exercise.id
        touched_exercise_ids.add(exercise.id)

        # Аналогично: у нового упражнения подходов нет — не трогаем связь.
        loaded_sets = [] if ex_is_new else list(exercise.sets)
        existing_sets = {
            s.client_uuid: s for s in loaded_sets if s.client_uuid is not None
        }
        existing_sets_by_id = {s.id: s for s in loaded_sets}
        set_by_client: dict[str, WorkoutSessionSet] = {}

        # Первый проход: создать/обновить подходы без разрешения parent.
        for set_snap in ex_snap.sets:
            workout_set = existing_sets.get(set_snap.client_uuid)
            if workout_set is None and set_snap.server_id is not None:
                workout_set = existing_sets_by_id.get(set_snap.server_id)
                if workout_set is not None:
                    workout_set.client_uuid = set_snap.client_uuid

            # Check contradictory identity references before tombstone/delete branches too.
            if set_snap.server_id is not None and (workout_set is None or workout_set.id != set_snap.server_id):
                linked = await db.scalar(select(WorkoutSessionSet.id).where(WorkoutSessionSet.id == set_snap.server_id))
                if linked is not None:
                    raise HTTPException(404, 'Workout set not found')
            if await child_was_deleted(db, workout, "workout_set", set_snap.client_uuid, set_snap.server_id):
                continue
            if set_snap.deleted:
                await record_child_deletion(db, workout, "workout_set", set_snap.client_uuid,
                                            workout_set.id if workout_set is not None else set_snap.server_id)
                if workout_set is not None:
                    await db.delete(workout_set)
                continue

            set_is_new = workout_set is None
            if set_is_new:
                workout_set = WorkoutSessionSet(
                    workout_session_exercise_id=exercise.id,
                    client_uuid=set_snap.client_uuid,
                )
                db.add(workout_set)

            previous_anomaly_inputs = anomaly_inputs(workout_set)
            previous_analytics = (deepcopy(workout_set.analytics_load_snapshot), deepcopy(workout_set.anomaly_review))
            if not set_is_new:
                await db.refresh(workout_set, with_for_update=True)
            previous_tracking = deepcopy(workout_set.performance_snapshot)
            await apply_tracking_payload(db, workout_set, set_snap, exercise, app_user_id, sync=True)
            if workout_set.performance_snapshot is None:
                apply_set_context(workout_set, set_snap, exercise, is_new=set_is_new)
            if was_finished and (previous_tracking != workout_set.performance_snapshot or
                    previous_analytics != (workout_set.analytics_load_snapshot, workout_set.anomaly_review)):
                raise HTTPException(409, {'error': 'history_revision_required'})
            workout_set.set_number = set_snap.set_number
            workout_set.set_type = set_snap.set_type
            if workout_set.performance_snapshot is None:
                workout_set.weight = set_snap.weight
            if workout_set.performance_snapshot is None:
                workout_set.reps = set_snap.reps
            if workout_set.performance_snapshot is None:
                workout_set.effort_level = set_snap.effort_level
            workout_set.notes = set_snap.notes
            workout_set.superset_round = set_snap.superset_round
            if workout_set.performance_snapshot is None:
                workout_set.is_completed = set_snap.is_completed
            requested_context = CONTEXT_KEYS & set_snap.model_fields_set
            if requested_context and workout_set.performance_snapshot is None:
                mode = (set_snap.load_mode if "load_mode" in requested_context else
                        (exercise.active_load_mode if set_is_new else workout_set.load_mode))
                gym_id = (set_snap.gym_profile_id if "gym_profile_id" in requested_context else
                          (workout.gym_profile_id if set_is_new else workout_set.gym_profile_id))
                setup_id = (set_snap.setup_id if "setup_id" in requested_context else
                            (exercise.active_setup_id if set_is_new else workout_set.setup_id))
                if "load_mode" in requested_context and mode != workout_set.load_mode and "setup_id" not in requested_context:
                    setup_id = None
                if "gym_profile_id" in requested_context and gym_id != workout_set.gym_profile_id and "setup_id" not in requested_context:
                    setup_id = None
                identities_changed = (set_is_new or mode != workout_set.load_mode
                                      or gym_id != workout_set.gym_profile_id
                                      or setup_id != workout_set.setup_id)
                if identities_changed:
                    try:
                        context = await resolve_set_context(
                            db, app_user_id, exercise, mode=mode, gym_id=gym_id,
                            setup_id=setup_id,
                            supplied_snapshot=set_snap.load_snapshot,
                        )
                    except ValueError as error:
                        raise HTTPException(status_code=400, detail=str(error)) from error
                    for key, value in context.items():
                        setattr(workout_set, key, value)
                    if "load_snapshot" in requested_context and set_snap.load_snapshot is None:
                        workout_set.load_snapshot = None
                elif "load_snapshot" in requested_context and set_snap.load_snapshot is None:
                    workout_set.load_snapshot = None
            if "warmup_snapshot" in set_snap.model_fields_set:
                workout_set.warmup_snapshot = snapshot_json(set_snap.warmup_snapshot)
                try:
                    validate_warmup_rows(exercise.warmup_group, [workout_set.warmup_snapshot])
                except ValueError as error:
                    raise HTTPException(status_code=422, detail=str(error)) from error
            if "shown_target_snapshot" in set_snap.model_fields_set and workout_set.performance_snapshot is None:
                workout_set.shown_target_snapshot = deepcopy(set_snap.shown_target_snapshot)
            # Ревью, находка 1: только когда поле реально пришло в снимке —
            # None (легаси-клиент/частичный снимок) не должен стирать
            # уже выставленный флаг записью False поверх него.
            if set_snap.is_max_reps is not None:
                workout_set.is_max_reps = set_snap.is_max_reps
            try:
                apply_circuit_set(workout_set, set_snap)
            except ValueError as error:
                raise HTTPException(422, detail=str(error)) from error
            workout_set.parent_set_id = None  # разрешим во втором проходе

            # Синк только помечает аномалию — не поднимаем HTTPException ни при
            # каком вердикте, иначе один кривой подход развалит весь снимок
            # тренировки (см. api/schemas/sync.py:28).
            if set_is_new or previous_anomaly_inputs != anomaly_inputs(workout_set) or "anomaly_confirmed" in set_snap.model_fields_set:
                await review_set(db, workout, exercise, workout_set, previous_review=previous_analytics[1],
                    confirmed=set_snap.anomaly_confirmed if 'anomaly_confirmed' in set_snap.model_fields_set else None)

            await db.flush()
            id_map[set_snap.client_uuid] = workout_set.id
            set_by_client[set_snap.client_uuid] = workout_set

        # Check the effective surviving rows, including omitted rows on partial pushes.
        if any("warmup_snapshot" in row.model_fields_set and not row.deleted for row in ex_snap.sets):
            effective = {row.id: row for row in loaded_sets if row not in db.deleted}
            effective.update({row.id: row for row in set_by_client.values()})
            group_id = (exercise.warmup_group or {}).get("id")
            rows = [row.warmup_snapshot for row in effective.values()
                    if row.warmup_snapshot and row.warmup_snapshot.get("group_id") == group_id
                    and not await child_was_deleted(db, workout, "workout_set", row.client_uuid, row.id)]
            try:
                validate_warmup_rows(exercise.warmup_group, rows)
            except ValueError as error:
                raise HTTPException(status_code=422, detail=str(error)) from error

        # Второй проход: связать дропсеты с родителями по client_uuid.
        for set_snap in ex_snap.sets:
            if set_snap.deleted or not set_snap.parent_client_uuid:
                continue
            child = set_by_client.get(set_snap.client_uuid)
            if child is None:
                continue
            child.parent_set_id = id_map.get(set_snap.parent_client_uuid)

    # Partial snapshots may omit an exercise entirely. A gym switch still has
    # to validate its effective active setup before making that gym current.
    if gym_changed:
        for exercise in loaded_exercises:
            if exercise.id in touched_exercise_ids:
                continue
            try:
                await resolve_set_context(
                    db, app_user_id, exercise, mode=exercise.active_load_mode,
                    gym_id=workout.gym_profile_id, setup_id=exercise.active_setup_id,
                )
            except ValueError as error:
                raise HTTPException(status_code=400, detail=str(error)) from error
    if needs_order_staging:
        # A partial snapshot leaves other server exercises intact. Restore their
        # previous positions where free; append only when a client position now
        # occupies that slot. Temporary positions cannot leak into the response.
        used_orders = set(target_order_by_snapshot.values())
        append_order = staging_base + len(loaded_exercises)
        for exercise in sorted(loaded_exercises, key=lambda e: original_order_by_id[e.id]):
            if exercise.id in staged_existing_ids:
                continue
            prior_order = original_order_by_id[exercise.id]
            if prior_order in used_orders:
                exercise.order_index = append_order
                used_orders.add(append_order)
                append_order += 1
            else:
                exercise.order_index = prior_order
                used_orders.add(prior_order)
        await db.flush()

    await apply_session_context(db, workout, payload, is_new=is_new)
    try:
        await validate_circuit_session(db, workout, force=had_circuit_attempts or any(
            row.circuit_attempt_id for exercise in payload.exercises for row in exercise.sets
        ))
    except ValueError as error:
        raise HTTPException(422, detail=str(error)) from error

    # 5. Новая версия — её клиент сохранит и пришлёт как base_version.
    workout.sync_version = (workout.sync_version or 0) + 1
    new_version = workout.sync_version

    # P0-09 C1: календарь запоминает факт и здесь тоже. Реальный путь
    # завершения тренировки идёт ЧЕРЕЗ ЭТУ РУЧКУ (офлайн-репозиторий
    # клиента шлёт снимок сюда, а не в устаревший /workouts/{id}/finish —
    # см. её докстринг), поэтому привязка к дню календаря без этого хука
    # никогда не срабатывала на боевом пути: mark_missed_days тем временем
    # исправно помечал те же дни пропущенными на следующий обход контекста.
    # guarded() изолирует падение в SAVEPOINT по тем же причинам, что и на
    # дублирующем (но живом) месте в workout_center.finish_workout.
    if workout.status == "finished":
        from api.services.volume.repository import attach_session_to_day, guarded

        await guarded(
            db,
            "привязка синхронизированной сессии к дню календаря",
            attach_session_to_day(db, app_user_id, workout),
        )

        # P1-14: реальный путь завершения тренировки идёт через эту ручку
        # (см. комментарий выше про календарь), поэтому пересчёт состояния
        # прогрессии и рекордов обязан жить здесь же. refresh_state в
        # workout_center.finish_workout остаётся нетронутым: ручка легаси,
        # но живая, и разводить два поведения незачем.
        #
        # workout.exercises здесь брать НЕЛЬЗЯ напрямую: для новой тренировки
        # (is_new=True) эта коллекция никогда не была прогружена selectinload'ом
        # (см. комментарий у loaded_exercises выше), а дочерние строки этого
        # запроса добавлены через сырой FK (workout_session_id=...), а не через
        # relationship — back_populates их в коллекцию не подмешивает. Доступ
        # к workout.exercises в этой точке — ленивая загрузка вне
        # greenlet-контекста (MissingGreenlet). Перечитываем тренировку тем же
        # набором selectinload, что и _load_detail: автофлаш AsyncSession перед
        # execute() уже сделал видимыми все правки этого запроса.
        #
        # Ревью (Finding 1): реселект + профиль + резолв фазы раньше шли
        # бэрами (без guarded()) — падение любого из них рвало бы весь
        # sync_workout мимо except IntegrityError, и db.commit() ниже не
        # выполнялся бы — тренировку теряли. Собираем их в один inner-корутину
        # и оборачиваем в один guarded(): без этих входов пересчёт прогрессии
        # всё равно невозможен, значит и падать они должны как один узел.
        async def _load_inputs():
            # populate_existing=True обязателен: без него select() при повторном
            # синке уже существующей тренировки вернёт ТОТ ЖЕ объект из identity
            # map, а его коллекция exercises уже прогружена строкой выше
            # (loaded_exercises = list(workout.exercises) для is_new=False) —
            # и SQLAlchemy не перепрогружает уже загруженную relationship-коллекцию
            # молча. Упражнения, добавленные этим же синком через сырой FK
            # (WorkoutSessionExercise(workout_session_id=...) в db.add() выше, а
            # не через relationship), в стухшей коллекции не появятся — рекорды
            # и прогрессия для них молча не пересчитаются.
            refreshed = (
                await db.execute(
                    select(WorkoutSession)
                    .where(WorkoutSession.id == workout.id)
                    .options(*_detail_options())
                    .execution_options(populate_existing=True)
                )
            ).scalar_one()

            # Входы движка добываются ровно так же, как в workout_center.py:709-721
            # (отдельного хелпера там нет — это инлайн, и разводить два способа
            # получения одних и тех же полей незачем).
            profile = (await db.execute(
                select(AppUserProfile).where(AppUserProfile.app_user_id == app_user_id)
            )).scalars().first()
            experience_level = profile.experience_level if profile else None
            settings = profile.settings if profile else None

            # Фаза мезоцикла одна на всю сессию — резолвим ОДИН раз до цикла,
            # иначе к уже существующему N+1 по load_history добавится ещё один.
            phase_effort_tier = await progression_repo.resolve_phase_effort_tier(
                db, workout.app_user_mesocycle_id, workout.mesocycle_phase,
                training_block_id=workout.training_block_id,
            )
            return refreshed, experience_level, settings, phase_effort_tier

        inputs = await guarded(
            db,
            "загрузка входов пересчёта прогрессии",
            _load_inputs(),
        )

        if inputs is not None:
            refreshed, experience_level, settings, phase_effort_tier = inputs
            exercise_ids = [se.exercise_id for se in refreshed.exercises]

            await guarded(
                db,
                "пересчёт личных рекордов",
                rebuild_records(db, app_user_id, exercise_ids),
            )

            # Гранулярность — по упражнению (осознанное решение): одно кривое
            # упражнение (например, build_context упал на битой истории) не
            # должно останавливать пересчёт остальных. se=se — обязательное
            # значение по умолчанию: без него замыкание ловит переменную
            # цикла по ссылке, и все итерации отработали бы над последним se.
            for se in refreshed.exercises:
                async def _refresh_one(se=se):
                    ctx = await progression_repo.build_context(
                        db, se, app_user_id, experience_level, settings,
                        phase_effort_tier=phase_effort_tier,
                    )
                    nxt = plan_exercise(
                        ctx,
                        override=override_for(settings, se.exercise_id),
                        provisional=True,
                    )
                    await progression_repo.refresh_state(
                        db, app_user_id, se.exercise_id, nxt
                    )

                await guarded(
                    db,
                    "пересчёт состояния прогрессии",
                    _refresh_one(se=se),
                )

    if before_analytics != await fingerprint(db, workout.id):
        await mark_dirty(db, app_user_id)
    await db.commit()
    workout_id = workout.id

    detail = await _load_detail(db, workout_id)
    return SyncWorkoutResponse(
        deleted=False, id_map=id_map, sync_version=new_version, workout=detail
    )


@router.post("/sync/observations", response_model=SyncObservationsResponse)
async def sync_observations(
    payload: SyncObservationsRequest,
    current_user: AppUser = Depends(get_current_app_user),
    db: AsyncSession = Depends(get_db),
) -> SyncObservationsResponse:
    """Принять пачку офлайн-наблюдений чек-ина. Идемпотентно по client_uuid.

    Отдельная ручка от /sync/workouts намеренно (спека P0-07 §12.1):
    наблюдения append-only и не участвуют ни в версионировании, ни в
    409/merge — тащить их в отточенную конфликтную логику P0-03 значило
    бы рисковать работающим кодом ради экономии одной ручки.
    """
    accepted = duplicates = 0
    for item in payload.observations:
        rows = await readiness_repo.save_signals(
            db,
            current_user.id,
            CheckinSignals(
                sleep=item.sleep,
                stress=item.stress,
                soreness=item.soreness,
                pain=item.pain,
            ),
            item.source,
            item.client_uuid,
        )
        if rows:
            accepted += 1
        else:
            # save_signals() отдаёт [] в двух разных ситуациях, и это не одно
            # и то же: (1) client_uuid уже встречался — настоящий повтор из
            # офлайн-очереди, честный дубль; (2) в самом item нет ни одного
            # ответа (sleep/stress/soreness/pain всё пусто) — по докстрингу
            # CheckinRequest пропущенный вопрос это не ошибка, а валидная
            # первая отправка, которой просто нечего было писать в БД.
            # Различить их можно без похода в БД — по содержимому payload:
            # если item пуст, значит нулевой rows объясняется этим, а не
            # тем, что client_uuid уже был.
            item_is_empty = (
                item.sleep is None
                and item.stress is None
                and not item.soreness
                and not item.pain
            )
            if item_is_empty:
                accepted += 1
            else:
                duplicates += 1
    await db.commit()
    return SyncObservationsResponse(accepted=accepted, duplicates=duplicates)


@router.get("/sync/changes", response_model=SyncChangesResponse)
async def sync_changes(
    since: datetime | None = Query(
        default=None,
        description=(
            "Курсор из предыдущего ответа (server_time). Пусто = первичная "
            "выгрузка: активная сессия + последние 30 дней."
        ),
    ),
    limit: int = Query(default=100, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    app_user: AppUser = Depends(get_current_app_user),
):
    """Дельта серверных изменений — восстановление и догон на устройстве.

    Отдаёт тренировки, изменившиеся после `since`, вместе с их версиями, плюс
    надгробия удалённых. Клиент двигает курсор на `server_time` только после
    полной успешной обработки страницы.
    """
    app_user_id = app_user.id
    now = (await db.execute(select(func.now()))).scalar_one()

    stmt = select(WorkoutSession).where(WorkoutSession.app_user_id == app_user_id)

    if since is None:
        # Первый pull (новое устройство / переустановка). Всю историю тянуть
        # нельзя: локальный репозиторий сериализуется целиком на каждый
        # введённый подход, и сотни тренировок сделали бы запись подхода
        # ощутимо медленной. История и так читается с сервера напрямую —
        # локально нужны незавершённая сессия и недавний контекст.
        stmt = stmt.where(
            or_(
                WorkoutSession.status.in_(("active", "paused")),
                WorkoutSession.updated_at > now - INITIAL_PULL_WINDOW,
            )
        )
    else:
        # Учитываем изменения ДЕТЕЙ: легаси-эндпоинты (workouts.py,
        # workout_supersets.py) правят подходы, не трогая строку тренировки, —
        # по одному лишь WorkoutSession.updated_at такие правки в дельту не попадут.
        child_changed = (
            select(WorkoutSessionExercise.id)
            .where(WorkoutSessionExercise.workout_session_id == WorkoutSession.id)
            .where(
                or_(
                    WorkoutSessionExercise.updated_at > since,
                    exists(
                        select(WorkoutSessionSet.id).where(
                            WorkoutSessionSet.workout_session_exercise_id
                            == WorkoutSessionExercise.id,
                            WorkoutSessionSet.updated_at > since,
                        )
                    ),
                )
            )
        )
        stmt = stmt.where(
            or_(WorkoutSession.updated_at > since, exists(child_changed))
        )

    # limit + 1 — чтобы отличить «есть ещё» без отдельного count.
    rows = (
        (
            await db.execute(
                stmt.order_by(WorkoutSession.updated_at.asc())
                .limit(limit + 1)
                .options(*_detail_options())
            )
        )
        .scalars()
        .all()
    )

    has_more = len(rows) > limit
    rows = list(rows[:limit])

    # Курсор: пока страницы не кончились, двигаем его на updated_at последней
    # отданной тренировки, а не на now() — иначе хвост дельты был бы потерян.
    # Значение консервативное (updated_at родителя может быть старше правки
    # ребёнка), поэтому в худшем случае тренировка приедет повторно — идемпотентно.
    cursor = rows[-1].updated_at if has_more and rows else now

    tomb_stmt = select(SyncTombstone).where(
        SyncTombstone.app_user_id == app_user_id,
        SyncTombstone.entity_type == "workout",
    )
    if since is not None:
        tomb_stmt = tomb_stmt.where(SyncTombstone.deleted_at > since)
    tombs = (await db.execute(tomb_stmt.limit(500))).scalars().all()

    # Предварительные предписания по всем упражнениям пользователя. Их немного
    # (по одному на упражнение с историей), и они нужны целиком: локальный
    # кэш обслуживает добавление любого упражнения офлайн.
    # Дизъюнкция, а не только next_prescription: упражнение с рекордами, но
    # без предписания (например, только что рассчитанными rebuild_records),
    # иначе выпало бы из выборки и потеряло бы свои рекорды в дельте.
    state_rows = (
        (
            await db.execute(
                select(UserExerciseProgressionState).where(
                    UserExerciseProgressionState.app_user_id == app_user_id,
                    or_(
                        UserExerciseProgressionState.next_prescription.isnot(None),
                        UserExerciseProgressionState.records.isnot(None),
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    prescriptions = {
        str(row.exercise_id): row.next_prescription
        for row in state_rows
        if row.next_prescription is not None
    }
    # P0-07 §9.2: якорь для офлайн-потолка. Едет рядом с предписанием и
    # из той же выборки — лишнего запроса не появляется.
    last_top_weights = {
        str(row.exercise_id): float(row.last_top_weight)
        for row in state_rows
        if row.last_top_weight is not None
    }
    # P1-14: личные рекорды. Та же выборка state_rows, лишнего запроса нет.
    exercise_records = {
        str(row.exercise_id): row.records
        for row in state_rows
        if row.records is not None
    }

    return SyncChangesResponse(
        workouts=rows,
        # Ключ — серверный id тренировки: он есть всегда, в отличие от client_uuid
        # (у созданных легаси-эндпоинтами тренировок его нет).
        versions={str(w.id): (w.sync_version or 0) for w in rows},
        tombstones=[
            SyncTombstoneItem(
                client_uuid=t.client_uuid,
                server_id=t.server_id,
                deleted_at=t.deleted_at,
            )
            for t in tombs
        ],
        prescriptions=prescriptions,
        last_top_weights=last_top_weights,
        exercise_records=exercise_records,
        server_time=cursor,
        has_more=has_more,
    )
