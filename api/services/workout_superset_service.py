from __future__ import annotations
from copy import deepcopy

import uuid
from collections import defaultdict
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, func, or_, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.services.models import WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet
from api.services.analytics.state import mark_dirty
from api.schemas.circuit import CircuitAttempt, CircuitFact
from api.services.circuit_storage import validate_circuit_session
from api.services.circuit_engine import circuit_tonnage, summarize_circuit, summarize_fixed_rounds


async def _structure_rows(session, workout_ids):
    await session.flush()
    # Refresh identities after acquiring the parent lock: a reused session may
    # still cache values from before a competing transaction committed.
    rows = (await session.scalars(select(WorkoutSessionExercise)
        .where(WorkoutSessionExercise.workout_session_id.in_(workout_ids))
        .order_by(WorkoutSessionExercise.id)
        .execution_options(populate_existing=True))).all()
    return [(row.id, row.order_index, row.superset_group) for row in rows]


async def _structure(session, owner, *, workout_id=None, session_exercise_id=None, superset_group=None):
    """Lock only affected owned workouts before reading their mutable structure.

    Group-only endpoints can touch multiple workouts with a reused group UUID;
    lock the resolved parents in ID order. No lifetime-history comparison.
    """
    statement = select(WorkoutSession.id).where(WorkoutSession.app_user_id == owner)
    if workout_id is not None:
        statement = statement.where(WorkoutSession.id == workout_id)
    else:
        selectors = []
        if session_exercise_id is not None:
            selectors.append(WorkoutSessionExercise.id == session_exercise_id)
        if superset_group is not None:
            selectors.append(WorkoutSessionExercise.superset_group == superset_group)
        if not selectors:
            raise ValueError('structural mutation requires a target')
        statement = statement.where(WorkoutSession.id.in_(select(
            WorkoutSessionExercise.workout_session_id).where(or_(*selectors))))
    workout_ids = tuple((await session.scalars(statement.order_by(WorkoutSession.id).with_for_update())).all())
    return workout_ids, await _structure_rows(session, workout_ids)


async def _finish_structure(session, owner, before):
    workout_ids, rows = before
    if rows != await _structure_rows(session, workout_ids):
        for workout_id in workout_ids:
            workout = await session.get(WorkoutSession, workout_id)
            try:
                await validate_circuit_session(session, workout)
            except ValueError as error:
                raise HTTPException(409, detail=str(error)) from error
        await mark_dirty(session, owner)
    await session.commit()


def ensure_unique_exercise_ids_for_new_superset(
    session_exercises: list[WorkoutSessionExercise],
) -> None:
    exercise_ids = [item.exercise_id for item in session_exercises]

    if len(exercise_ids) != len(set(exercise_ids)):
        raise HTTPException(
            status_code=400,
            detail="Нельзя создать суперсет с повторяющимися упражнениями.",
        )

class WorkoutSupersetService:
    @staticmethod
    def _set_weight_to_float(value: Decimal | float | int | None) -> float:
        if value is None:
            return 0.0
        return float(value)

    @staticmethod
    def _sets_count(session_exercise: WorkoutSessionExercise) -> int:
        return len(session_exercise.sets or [])

    @staticmethod
    def _volume_total(session_exercise: WorkoutSessionExercise) -> float:
        total = 0.0
        for set_item in session_exercise.sets or []:
            if getattr(set_item, "circuit_fact", None):
                total += circuit_tonnage(set_item.circuit_fact)
                continue
            weight = WorkoutSupersetService._set_weight_to_float(set_item.weight)
            reps = set_item.reps or 0
            total += weight * reps
        return total

    @staticmethod
    def _rounds_completed(exercises: list[WorkoutSessionExercise]) -> int:
        if not exercises:
            return 0
        return WorkoutSupersetService._round_summary(exercises).completed_rounds

    @staticmethod
    def _round_summary(exercises, definition=None, attempt=None):
        ids = {member["exercise_id"]: member["member_id"] for member in (definition or {}).get("members", [])}
        return summarize_fixed_rounds([
            (ids.get(exercise.exercise_id, str(exercise.id)) if ids else str(exercise.id),
             exercise.sets or [], getattr(exercise, "target_sets", None))
            for exercise in exercises
        ], (definition or {}).get("planned_rounds"), (attempt or {}).get("skipped_positions", []))

    @staticmethod
    def _sets_total(exercises: list[WorkoutSessionExercise]) -> int:
        return sum(WorkoutSupersetService._sets_count(ex) for ex in exercises)

    @staticmethod
    def _volume_group_total(exercises: list[WorkoutSessionExercise]) -> float:
        return sum(WorkoutSupersetService._volume_total(ex) for ex in exercises)

    @staticmethod
    def _has_incomplete_round(exercises: list[WorkoutSessionExercise]) -> bool:
        if not exercises:
            return False
        return WorkoutSupersetService._round_summary(exercises).has_incomplete_round

    @staticmethod
    def _first_incomplete_session_exercise_id(
        exercises: list[WorkoutSessionExercise],
    ) -> int | None:
        if not exercises:
            return None

        pending = WorkoutSupersetService._round_summary(exercises).pending_members
        for exercise in sorted(exercises, key=lambda ex: ex.order_index):
            if str(exercise.id) in pending:
                return exercise.id

        return None

    @staticmethod
    def _superset_label_map(
        session_exercises: list[WorkoutSessionExercise],
    ) -> dict[str, str]:
        ordered_groups: list[str] = []
        seen: set[str] = set()

        for exercise in sorted(session_exercises, key=lambda ex: ex.order_index):
            if not exercise.superset_group:
                continue
            group = str(exercise.superset_group)
            if group in seen:
                continue
            seen.add(group)
            ordered_groups.append(group)

        labels: dict[str, str] = {}
        for idx, group in enumerate(ordered_groups):
            labels[group] = chr(ord("A") + idx)

        return labels

    @staticmethod
    def _serialize_set(set_item: WorkoutSessionSet) -> dict:
        return {
            "performance_snapshot": deepcopy(set_item.performance_snapshot),
            "performance_revision": set_item.performance_revision,
            "analytics_load_snapshot": deepcopy(set_item.analytics_load_snapshot),
            "anomaly_review": deepcopy(set_item.anomaly_review),
            "id": set_item.id,
            "set_number": set_item.set_number,
            "weight": float(set_item.weight) if set_item.weight is not None else None,
            "reps": set_item.reps,
            "effort_level": set_item.effort_level,
            "notes": set_item.notes,
            "is_completed": set_item.is_completed,
            "set_type": set_item.set_type,
            "parent_set_id": set_item.parent_set_id,
            "superset_round": set_item.superset_round,
        }

    @staticmethod
    async def _get_last_performance_sets(
        session: AsyncSession,
        app_user_id: int,
        exercise_id: int,
    ) -> list[dict]:
        stmt = (
            select(WorkoutSession)
            .join(
                WorkoutSessionExercise,
                WorkoutSessionExercise.workout_session_id == WorkoutSession.id,
            )
            .where(
                WorkoutSession.app_user_id == app_user_id,
                WorkoutSession.status == "finished",
                WorkoutSessionExercise.exercise_id == exercise_id,
            )
            .options(
                selectinload(WorkoutSession.exercises).selectinload(
                    WorkoutSessionExercise.sets
                ),
                selectinload(WorkoutSession.exercises).selectinload(
                    WorkoutSessionExercise.exercise
                ),
            )
            .order_by(WorkoutSession.finished_at.desc())
        )

        result = await session.execute(stmt)
        workout = result.scalars().first()

        if not workout:
            return []

        session_exercise = next(
            (item for item in workout.exercises if item.exercise_id == exercise_id),
            None,
        )

        if not session_exercise:
            return []

        completed_sets = [s for s in session_exercise.sets if s.is_completed]
        return [dict(WorkoutSupersetService._serialize_set(set_item),
                     source_workout_id=workout.id,
                     source_analytics_snapshot=deepcopy(workout.analytics_snapshot))
                for set_item in completed_sets]

    @staticmethod
    async def get_workout_session_exercises(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
    ) -> list[WorkoutSessionExercise]:
        stmt = (
            select(WorkoutSession)
            .where(
                WorkoutSession.id == workout_id,
                WorkoutSession.app_user_id == app_user_id,
            )
            .options(
                selectinload(WorkoutSession.exercises).selectinload(
                    WorkoutSessionExercise.exercise
                ),
                selectinload(WorkoutSession.exercises).selectinload(
                    WorkoutSessionExercise.sets
                ),
            )
        )

        result = await session.execute(stmt)
        workout = result.scalar_one_or_none()

        if workout is None:
            raise HTTPException(status_code=404, detail="Workout not found")

        return sorted(workout.exercises, key=lambda ex: ex.order_index)

    @staticmethod
    async def build_workout_structure(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
    ) -> list[dict]:
        session_exercises = await WorkoutSupersetService.get_workout_session_exercises(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        labels = WorkoutSupersetService._superset_label_map(session_exercises)
        definitions, attempts = (await session.execute(
            select(WorkoutSession.circuit_blocks, WorkoutSession.circuit_attempts).where(WorkoutSession.id == workout_id)
        )).one()
        circuits = {block["group_id"]: block for block in definitions or []}
        latest_attempts = {attempt["group_id"]: attempt for attempt in attempts or []}

        grouped: dict[str, list[WorkoutSessionExercise]] = defaultdict(list)
        for exercise in session_exercises:
            if exercise.superset_group:
                grouped[str(exercise.superset_group)].append(exercise)

        items: list[dict] = []
        emitted_supersets: set[str] = set()

        for exercise in session_exercises:
            if not exercise.superset_group:
                items.append(
                    {
                        "type": "exercise",
                        "session_exercise_id": exercise.id,
                        "tracking_defaults": deepcopy(exercise.tracking_defaults),
                        "analytics_load_defaults": deepcopy(exercise.analytics_load_defaults),
                        "order_index": exercise.order_index,
                        "exercise_id": exercise.exercise_id,
                        "exercise_name": exercise.exercise.name if exercise.exercise else "Без названия",
                        "sets_count": WorkoutSupersetService._sets_count(exercise),
                        "volume_total": WorkoutSupersetService._volume_total(exercise),
                        "sets": [
                            WorkoutSupersetService._serialize_set(set_item)
                            for set_item in exercise.sets
                        ],
                    }
                )
                continue

            group = str(exercise.superset_group)
            if group in emitted_supersets:
                continue

            emitted_supersets.add(group)
            group_exercises = sorted(grouped[group], key=lambda ex: ex.order_index)
            block = circuits.get(group, {})
            attempt = latest_attempts.get(group)
            summary = WorkoutSupersetService._round_summary(group_exercises, block, attempt)
            timed = block.get("mode") == "timed_amrap"
            completed = summary.completed_rounds
            if timed:
                facts = [CircuitFact.model_validate(row.circuit_fact)
                         for exercise in group_exercises for row in exercise.sets if row.circuit_fact]
                completed = summarize_circuit(CircuitAttempt.model_validate(attempt), facts).completed_rounds if attempt else 0

            items.append(
                {
                    "type": "superset",
                    "superset_group": group,
                    "label": labels.get(group, "A"),
                    "order_index": min(ex.order_index for ex in group_exercises),
                    "circuit_mode": block.get("mode"),
                    "planned_rounds": block.get("planned_rounds"),
                    "time_limit_seconds": block.get("time_limit_seconds"),
                    "current_round": (attempt or {}).get("current_round", 1) if timed else summary.current_round,
                    "rounds_completed": completed,
                    "sets_total": WorkoutSupersetService._sets_total(group_exercises),
                    "volume_total": WorkoutSupersetService._volume_group_total(group_exercises),
                    "has_incomplete_round": not timed and summary.has_incomplete_round,
                    "exercises": [
                        {
                            "session_exercise_id": ex.id,
                            "tracking_defaults": deepcopy(ex.tracking_defaults),
                            "analytics_load_defaults": deepcopy(ex.analytics_load_defaults),
                            "order_index": ex.order_index,
                            "exercise_id": ex.exercise_id,
                            "exercise_name": ex.exercise.name if ex.exercise else "Без названия",
                            "sets_count": WorkoutSupersetService._sets_count(ex),
                            "volume_total": WorkoutSupersetService._volume_total(ex),
                        }
                        for ex in group_exercises
                    ],
                }
            )

        return items

    @staticmethod
    async def create_superset(
            session: AsyncSession,
            workout_id: int,
            app_user_id: int,
            source_session_exercise_id: int,
            target_session_exercise_ids: list[int],
    ) -> str:
        before = await _structure(session, app_user_id, workout_id=workout_id)
        if not target_session_exercise_ids:
            raise HTTPException(
                status_code=400,
                detail="At least one target exercise is required",
            )

        all_session_exercise_ids = [
            source_session_exercise_id,
            *target_session_exercise_ids,
        ]

        if len(all_session_exercise_ids) != len(set(all_session_exercise_ids)):
            raise HTTPException(
                status_code=400,
                detail="В суперсете не должно быть повторяющихся упражнений.",
            )

        session_exercises = await WorkoutSupersetService.get_workout_session_exercises(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        exercises_by_id = {exercise.id: exercise for exercise in session_exercises}
        source = exercises_by_id.get(source_session_exercise_id)

        if source is None:
            raise HTTPException(status_code=404, detail="Source exercise not found")

        selected: list[WorkoutSessionExercise] = [source]

        for target_id in target_session_exercise_ids:
            target = exercises_by_id.get(target_id)
            if target is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Target exercise {target_id} not found",
                )
            selected.append(target)

        exercise_ids = [exercise.exercise_id for exercise in selected]
        if len(exercise_ids) != len(set(exercise_ids)):
            raise HTTPException(
                status_code=400,
                detail="Нельзя создать суперсет с повторяющимися упражнениями.",
            )

        superset_group = str(uuid4())

        for exercise in selected:
            exercise.superset_group = superset_group

        selected_sorted = sorted(selected, key=lambda ex: ex.order_index)

        start_order = min(ex.order_index for ex in selected_sorted)
        for idx, exercise in enumerate(selected_sorted):
            exercise.order_index = start_order + idx

        await _finish_structure(session, app_user_id, before)
        return superset_group

    @staticmethod
    async def add_existing_exercise_to_superset(
        session: AsyncSession,
        app_user_id: int,
        superset_group: str,
        session_exercise_id: int,
    ) -> None:
        before = await _structure(session, app_user_id, session_exercise_id=session_exercise_id, superset_group=superset_group)
        stmt = (
            select(WorkoutSessionExercise)
            .join(
                WorkoutSession,
                WorkoutSession.id == WorkoutSessionExercise.workout_session_id,
            )
            .where(
                WorkoutSession.app_user_id == app_user_id,
                or_(WorkoutSessionExercise.id == session_exercise_id,
                    WorkoutSessionExercise.superset_group == superset_group),
            )
            .options(selectinload(WorkoutSessionExercise.exercise))
        )

        result = await session.execute(stmt)
        exercises = result.scalars().all()

        group_exercises = [ex for ex in exercises if str(ex.superset_group or "") == superset_group]
        candidate = next((ex for ex in exercises if ex.id == session_exercise_id), None)

        if not group_exercises:
            raise HTTPException(status_code=404, detail="Superset not found")

        if candidate is None:
            raise HTTPException(status_code=404, detail="Exercise not found")

        if candidate.workout_session_id != group_exercises[0].workout_session_id:
            raise HTTPException(
                status_code=400,
                detail="Exercise belongs to another workout",
            )

        if str(candidate.superset_group or "") == superset_group:
            return

        candidate.superset_group = superset_group
        candidate.order_index = max(ex.order_index for ex in group_exercises) + 1

        await _finish_structure(session, app_user_id, before)

    @staticmethod
    async def add_new_exercise_to_superset(
            session: AsyncSession,
            app_user_id: int,
            superset_group: str,
            exercise_id: int,
            target_sets: int | None = None,
    ):
        before = await _structure(session, app_user_id, superset_group=superset_group)
        member_result = await session.execute(
            select(WorkoutSessionExercise)
            .join(
                WorkoutSession,
                WorkoutSession.id == WorkoutSessionExercise.workout_session_id,
            )
            .where(
                WorkoutSessionExercise.superset_group == superset_group,
                WorkoutSession.app_user_id == app_user_id,
            )
        )
        members = member_result.scalars().all()

        if not members:
            raise ValueError("Суперсет не найден")

        workout_session_id = members[0].workout_session_id

        max_order_result = await session.execute(
            select(func.max(WorkoutSessionExercise.order_index)).where(
                WorkoutSessionExercise.workout_session_id == workout_session_id
            )
        )
        max_order_index = max_order_result.scalar_one_or_none()
        next_order_index = (max_order_index or 0) + 1

        # P0-06 C1, осознанно отложено: движок здесь НЕ вызывается —
        # new_session_exercise.prescription остаётся пустым. Этот метод не
        # роутер: он не знает app_user_id профиля отдельно от app_user_id
        # параметра метода (это есть), но experience_level/settings и фазу
        # мезоцикла (workout_session_id -> WorkoutSession.app_user_mesocycle_id/
        # mesocycle_phase) сюда не тянет ни один вызывающий код сегодня —
        # calling-side (workout_supersets router) тоже их не грузит. Довести
        # до состояния "вызывает движок как add_exercise_to_workout" — отдельная
        # задача с проверкой всех вызывающих мест, не молчаливый пропуск.
        new_session_exercise = WorkoutSessionExercise(
            workout_session_id=workout_session_id,
            exercise_id=exercise_id,
            order_index=next_order_index,
            superset_group=superset_group,
            target_sets=target_sets,
            notes=None,
        )

        session.add(new_session_exercise)
        await _finish_structure(session, app_user_id, before)
        await session.refresh(new_session_exercise)

        return new_session_exercise

    @staticmethod
    async def remove_exercise_from_superset(
        session: AsyncSession,
        app_user_id: int,
        superset_group: str,
        session_exercise_id: int,
    ) -> None:
        before = await _structure(session, app_user_id, superset_group=superset_group)
        stmt = (
            select(WorkoutSessionExercise)
            .join(
                WorkoutSession,
                WorkoutSession.id == WorkoutSessionExercise.workout_session_id,
            )
            .where(
                WorkoutSession.app_user_id == app_user_id,
                WorkoutSessionExercise.superset_group == superset_group,
            )
            .options(
                selectinload(WorkoutSessionExercise.exercise),
                selectinload(WorkoutSessionExercise.sets),
            )
        )

        result = await session.execute(stmt)
        exercises = result.scalars().all()

        group_exercises = [ex for ex in exercises if str(ex.superset_group or "") == superset_group]
        target = next((ex for ex in group_exercises if ex.id == session_exercise_id), None)

        if target is None:
            raise HTTPException(status_code=404, detail="Exercise not found in superset")

        target.superset_group = None

        remaining = [ex for ex in group_exercises if ex.id != session_exercise_id]
        if len(remaining) == 1:
            remaining[0].superset_group = None

        await _finish_structure(session, app_user_id, before)

    @staticmethod
    async def get_superset_flow(
            session: AsyncSession,
            app_user_id: int,
            superset_group: str,
            workout_id: int | None = None,
    ) -> dict:
        source = select(WorkoutSession.id).where(
            WorkoutSession.app_user_id == app_user_id,
            WorkoutSession.exercises.any(WorkoutSessionExercise.superset_group == superset_group),
        )
        if workout_id is not None:
            source = source.where(WorkoutSession.id == workout_id)
        source = source.order_by(case((WorkoutSession.status.in_(("active", "paused")), 0), else_=1),
                                 WorkoutSession.started_at.desc(), WorkoutSession.id.desc()).limit(1)
        stmt = (
            select(WorkoutSessionExercise)
            .join(
                WorkoutSession,
                WorkoutSession.id == WorkoutSessionExercise.workout_session_id,
            )
            .where(
                WorkoutSession.app_user_id == app_user_id,
                WorkoutSessionExercise.superset_group == superset_group,
            )
            .options(
                selectinload(WorkoutSessionExercise.exercise),
                selectinload(WorkoutSessionExercise.sets),
            )
            .order_by(WorkoutSessionExercise.order_index)
        )

        result = await session.execute(stmt.where(WorkoutSession.id == source.scalar_subquery()))
        exercises = result.scalars().all()

        if not exercises:
            raise HTTPException(status_code=404, detail="Superset not found")

        workout_id = exercises[0].workout_session_id

        labels = WorkoutSupersetService._superset_label_map(exercises)
        label = labels.get(superset_group, "A")

        workout = await session.get(WorkoutSession, workout_id)
        block = next((item for item in workout.circuit_blocks or [] if item["group_id"] == superset_group), {})
        attempt = next((item for item in reversed(workout.circuit_attempts or []) if item["group_id"] == superset_group), None)
        member_ids = {member["exercise_id"]: member["member_id"] for member in block.get("members", [])}
        def member_key(exercise):
            return member_ids.get(exercise.exercise_id, str(exercise.id))

        summary = WorkoutSupersetService._round_summary(exercises, block, attempt)
        rounds_completed = summary.completed_rounds
        current_round_number = summary.current_round or block.get("planned_rounds") or rounds_completed + 1
        has_incomplete_round = summary.has_incomplete_round
        first_incomplete_session_exercise_id = next(
            (exercise.id for exercise in exercises if member_key(exercise) in summary.pending_members), None,
        )

        items = []
        for exercise in exercises:
            last_performance_sets = await WorkoutSupersetService._get_last_performance_sets(
                session=session,
                app_user_id=app_user_id,
                exercise_id=exercise.exercise_id,
            )

            items.append(
                {
                    "session_exercise_id": exercise.id,
                    "tracking_defaults": deepcopy(exercise.tracking_defaults),
                    "analytics_load_defaults": deepcopy(exercise.analytics_load_defaults),
                    "order_index": exercise.order_index,
                    "exercise_id": exercise.exercise_id,
                    "exercise_name": exercise.exercise.name if exercise.exercise else "Без названия",
                    "sets": [
                        WorkoutSupersetService._serialize_set(set_item)
                        for set_item in exercise.sets
                    ],
                    "last_performance_sets": last_performance_sets,
                    "is_current_round_completed": current_round_number in summary.performed_by_member[member_key(exercise)],
                    "recommended_rir": exercise.recommended_rir,
                    "recommended_rep_min": exercise.recommended_rep_min,
                    "recommended_rep_max": exercise.recommended_rep_max,
                    "target_sets": exercise.target_sets
                }
            )

        return {
            "workout_id": workout_id,
            "analytics_snapshot": deepcopy(workout.analytics_snapshot),
            "superset_group": superset_group,
            "label": label,
            "rounds_completed": rounds_completed,
            "current_round_number": current_round_number,
            "has_incomplete_round": has_incomplete_round,
            "first_incomplete_session_exercise_id": first_incomplete_session_exercise_id,
            "exercises": items,
        }

    @staticmethod
    async def cleanup_single_member_supersets(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
        *, commit: bool = True,
    ) -> None:
        before = await _structure(session, app_user_id, workout_id=workout_id) if commit else None
        session_exercises = await WorkoutSupersetService.get_workout_session_exercises(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        grouped: dict[str, list[WorkoutSessionExercise]] = defaultdict(list)
        for exercise in session_exercises:
            if exercise.superset_group:
                grouped[str(exercise.superset_group)].append(exercise)

        changed = False
        for _, items in grouped.items():
            if len(items) == 1:
                items[0].superset_group = None
                changed = True

        if changed:
            if commit:
                await _finish_structure(session, app_user_id, before)
            else:
                await session.flush()

    @staticmethod
    async def delete_superset(
        session: AsyncSession,
        app_user_id: int,
        superset_group: str,
    ) -> None:
        before = await _structure(session, app_user_id, superset_group=superset_group)
        stmt = (
            select(WorkoutSessionExercise)
            .join(
                WorkoutSession,
                WorkoutSession.id == WorkoutSessionExercise.workout_session_id,
            )
            .where(
                WorkoutSession.app_user_id == app_user_id,
                WorkoutSessionExercise.superset_group == superset_group,
            )
        )

        result = await session.execute(stmt)
        exercises = result.scalars().all()

        if not exercises:
            raise HTTPException(status_code=404, detail="Superset not found")

        for exercise in exercises:
            exercise.superset_group = None

        await _finish_structure(session, app_user_id, before)

    @staticmethod
    async def get_workout_session_exercises_map(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
    ) -> dict[int, WorkoutSessionExercise]:
        session_exercises = await WorkoutSupersetService.get_workout_session_exercises(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )
        return {exercise.id: exercise for exercise in session_exercises}

    @staticmethod
    async def cleanup_superset_groups_after_reorder(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
        *, commit: bool = True,
    ) -> None:
        before = await _structure(session, app_user_id, workout_id=workout_id) if commit else None
        session_exercises = await WorkoutSupersetService.get_workout_session_exercises(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        grouped: dict[str, list[WorkoutSessionExercise]] = defaultdict(list)

        for exercise in session_exercises:
            if exercise.superset_group:
                grouped[str(exercise.superset_group)].append(exercise)

        changed = False
        for _, members in grouped.items():
            if len(members) == 1:
                members[0].superset_group = None
                changed = True

        if changed:
            if commit:
                await _finish_structure(session, app_user_id, before)
            else:
                await session.flush()

    @staticmethod
    async def reorder_workout_structure(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
        items: list[dict],
    ) -> None:
        before = await _structure(session, app_user_id, workout_id=workout_id)
        exercises_map = await WorkoutSupersetService.get_workout_session_exercises_map(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        next_order_index = 0
        touched_ids: set[int] = set()

        for item in items:
            item_type = item.get("type")

            if item_type == "exercise":
                session_exercise_id = item["session_exercise_id"]
                exercise = exercises_map.get(session_exercise_id)

                if exercise is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"Exercise {session_exercise_id} not found",
                    )

                exercise.order_index = next_order_index
                exercise.superset_group = None

                touched_ids.add(exercise.id)
                next_order_index += 1
                continue

            if item_type == "superset":
                superset_group = item["superset_group"]
                members = item.get("members", [])

                if not members:
                    continue

                for member in members:
                    session_exercise_id = member["session_exercise_id"]
                    exercise = exercises_map.get(session_exercise_id)

                    if exercise is None:
                        raise HTTPException(
                            status_code=404,
                            detail=f"Exercise {session_exercise_id} not found",
                        )

                    exercise.order_index = next_order_index
                    exercise.superset_group = superset_group

                    touched_ids.add(exercise.id)
                    next_order_index += 1

                continue

            raise HTTPException(
                status_code=400,
                detail=f"Unsupported item type: {item_type}",
            )

        # Все упражнения тренировки должны быть описаны в payload
        untouched = [ex_id for ex_id in exercises_map.keys() if ex_id not in touched_ids]
        if untouched:
            raise HTTPException(
                status_code=400,
                detail=f"Some workout exercises are missing in reorder payload: {untouched}",
            )


        await WorkoutSupersetService.cleanup_superset_groups_after_reorder(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id, commit=False,
        )
        await _finish_structure(session, app_user_id, before)

    @staticmethod
    async def move_exercise_to_superset(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
        session_exercise_id: int,
        superset_group: str,
    ) -> None:
        before = await _structure(session, app_user_id, workout_id=workout_id)
        exercises_map = await WorkoutSupersetService.get_workout_session_exercises_map(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        exercise = exercises_map.get(session_exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="Exercise not found")

        exercise.superset_group = superset_group

        await WorkoutSupersetService.cleanup_superset_groups_after_reorder(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id, commit=False,
        )
        await _finish_structure(session, app_user_id, before)

    @staticmethod
    async def move_exercise_out_of_superset(
        session: AsyncSession,
        workout_id: int,
        app_user_id: int,
        session_exercise_id: int,
    ) -> None:
        before = await _structure(session, app_user_id, workout_id=workout_id)
        exercises_map = await WorkoutSupersetService.get_workout_session_exercises_map(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id,
        )

        exercise = exercises_map.get(session_exercise_id)
        if exercise is None:
            raise HTTPException(status_code=404, detail="Exercise not found")

        exercise.superset_group = None

        await WorkoutSupersetService.cleanup_superset_groups_after_reorder(
            session=session,
            workout_id=workout_id,
            app_user_id=app_user_id, commit=False,
        )
        await _finish_structure(session, app_user_id, before)

    async def start_superset(
            db: AsyncSession,
            session_exercise_id: int,
    ) -> WorkoutSessionExercise:
        owner = await db.scalar(select(WorkoutSession.app_user_id).join(
            WorkoutSessionExercise, WorkoutSessionExercise.workout_session_id == WorkoutSession.id)
            .where(WorkoutSessionExercise.id == session_exercise_id))
        before = await _structure(db, owner, session_exercise_id=session_exercise_id)
        result = await db.execute(
            select(WorkoutSessionExercise).where(
                WorkoutSessionExercise.id == session_exercise_id
            )
        )
        session_exercise = result.scalar_one_or_none()

        if session_exercise is None:
            raise ValueError("Упражнение тренировки не найдено")

        if session_exercise.superset_group:
            return session_exercise

        session_exercise.superset_group = str(uuid.uuid4())

        await _finish_structure(db, owner, before)
        await db.refresh(session_exercise)

        return session_exercise
