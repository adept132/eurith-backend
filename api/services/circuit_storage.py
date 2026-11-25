from __future__ import annotations

from sqlalchemy import select

from api.schemas.circuit import CircuitAttempt, CircuitFact
from api.services.models import WorkoutSessionExercise, WorkoutSessionSet


def apply_circuit_set(row, incoming):
    if "circuit_fact" in incoming.model_fields_set:
        row.circuit_fact = incoming.circuit_fact.model_dump(mode="json") if incoming.circuit_fact else None
    if "circuit_attempt_id" in incoming.model_fields_set:
        row.circuit_attempt_id = incoming.circuit_attempt_id
    if row.circuit_fact is None:
        if row.circuit_attempt_id is not None:
            raise ValueError("circuit attempt requires a fact")
        return
    fact = CircuitFact.model_validate(row.circuit_fact)
    if fact.position.attempt_id != row.circuit_attempt_id or fact.client_uuid != row.client_uuid:
        raise ValueError("circuit fact identity does not match its row")
    if row.performance_snapshot is not None or incoming.parent_client_uuid is not None:
        raise ValueError("timed circuit facts require a separate root row")
    row.is_completed = fact.state == "performed"
    row.set_type = fact.set_type
    row.superset_round = fact.position.round_number
    row.weight = None
    row.reps = None
    row.effort_level = None
    row.is_max_reps = False


async def validate_circuit_session(db, workout, *, force=False):
    attempts = {record["attempt_id"]: CircuitAttempt.model_validate(record)
                for record in workout.circuit_attempts or []}
    if len(attempts) != len(workout.circuit_attempts or []):
        raise ValueError("duplicate circuit attempts")
    if len({block["group_id"] for block in workout.circuit_blocks or []}) != len(workout.circuit_blocks or []):
        raise ValueError("duplicate circuit groups")
    open_groups = set()
    for attempt in attempts.values():
        if attempt.status == "saved":
            continue
        if attempt.status == 'running':
            if attempt.group_id in open_groups:
                raise ValueError("multiple running attempts in a circuit group")
            open_groups.add(attempt.group_id)
        if attempt.block.mode == "timed_amrap" and workout.status in ("paused", "finished"):
            raise ValueError("save the timed circuit result before pausing or finishing")
    if not attempts and not workout.circuit_blocks and not force:
        return
    exercises = (await db.scalars(select(WorkoutSessionExercise).where(
        WorkoutSessionExercise.workout_session_id == workout.id,
    ))).all()
    by_client = {exercise.client_uuid: exercise for exercise in exercises}
    for attempt in attempts.values():
        for member in attempt.block.members:
            binding = attempt.member_bindings.get(member.member_id)
            exercise = by_client.get(binding)
            if attempt.status == "saved":
                continue
            if (exercise is None or exercise.exercise_id != member.exercise_id
                    or (attempt.status != 'saved' and str(exercise.superset_group) != attempt.group_id)):
                raise ValueError("circuit member refers to a different session exercise")
    for attempt in attempts.values():
        if attempt.status != 'saved' and attempt.block.mode == 'timed_amrap' and len(attempt.block.members) != sum(
            str(exercise.superset_group) == attempt.group_id for exercise in exercises
        ):
            raise ValueError('active circuit composition cannot change')
    pairs = (await db.execute(select(WorkoutSessionSet, WorkoutSessionExercise)
                             .join(WorkoutSessionExercise)
                             .where(WorkoutSessionExercise.workout_session_id == workout.id,
                                    WorkoutSessionSet.circuit_attempt_id.is_not(None)))).all()
    positions = set()
    for row, exercise in pairs:
        fact = CircuitFact.model_validate(row.circuit_fact)
        attempt = attempts.get(fact.position.attempt_id)
        member = next((item for item in attempt.block.members if item.member_id == fact.position.member_id), None) if attempt else None
        if (attempt is None or attempt.block.mode != "timed_amrap" or member is None
                or member.exercise_id != exercise.exercise_id
                or attempt.member_bindings.get(member.member_id) != exercise.client_uuid
                or member.metric != fact.metric):
            raise ValueError("circuit fact refers to a different attempt or exercise")
        key = (attempt.attempt_id, fact.position.round_number, member.member_id)
        if key in positions:
            raise ValueError("duplicate circuit position")
        positions.add(key)
