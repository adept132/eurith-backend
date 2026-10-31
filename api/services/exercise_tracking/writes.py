"""Canonical set writes; callers hold row locks and own the transaction."""
from copy import deepcopy
from fastapi import HTTPException
from sqlalchemy import select
from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingResult
from .config import enabled

PROJECTIONS = {'weight', 'reps', 'effort_level', 'is_completed', 'shown_target_snapshot',
               'gym_profile_id', 'setup_id', 'load_mode', 'load_snapshot', 'analytics_load_snapshot'}


class TrackingWriteConflict(HTTPException):
    def __init__(self, code):
        self.code = code
        super().__init__(409, {'error': code})


def apply_tracking_update(row, snapshot: TrackingSetSnapshot, expected_revision: int) -> None:
    revision = row.performance_revision or 0
    if expected_revision is None or expected_revision != revision:
        raise TrackingWriteConflict('tracking_revision_conflict')
    value = snapshot.model_dump(mode='json')
    result = snapshot.result
    load = result.load
    # Actual load is never inferred from an assignment, nor are seconds/steps reps.
    weight = load.weight_kg if load and load.mode in {'external_weight', 'added_weight'} else None
    row.performance_snapshot = value
    row.performance_revision = revision + 1
    row.weight = weight
    row.reps = result.actual_reps if snapshot.profile.metric == 'reps' else None
    row.effort_level = result.effort_level
    row.is_completed = result.state == 'performed'
    row.shown_target_snapshot = ({'schema_version': 1, 'tracking_target': snapshot.target.model_dump(mode='json')}
                                 if snapshot.target else None)
    row.gym_profile_id = snapshot.equipment_context.gym_profile_id
    row.setup_id = snapshot.equipment_context.setup_id
    row.load_mode = snapshot.equipment_context.load_mode
    row.load_snapshot = None
    # P1-08 only supports physical kilograms × repetitions.
    analytics = getattr(row, 'analytics_load_snapshot', None)
    if (snapshot.profile.metric == 'reps' and load and load.mode in {'bodyweight', 'added_weight', 'assistance_kg'}
            and analytics and analytics.get('input_basis') == 'body_components'):
        row.analytics_load_snapshot = dict(analytics, added_load_kg=load.weight_kg or 0,
                                          assistance_kg=load.assistance_kg or 0)
    elif not (snapshot.profile.metric == 'reps' and load and load.mode == 'external_weight'):
        row.analytics_load_snapshot = None


def guard_legacy_update(row, payload):
    if not getattr(row, "performance_snapshot", None) or getattr(payload, 'performance_snapshot', None) is not None:
        return
    for name in PROJECTIONS & payload.model_fields_set:
        value = getattr(payload, name)
        if hasattr(value, 'model_dump'):
            value = value.model_dump(mode='json')
        current = getattr(row, name, None)
        if value != current:
            raise TrackingWriteConflict('tracking_context_required')


def pending_copy(value):
    snapshot = TrackingSetSnapshot.model_validate(deepcopy(value))
    return snapshot.model_copy(update={'result': TrackingResult(state='pending')})


async def apply_tracking_payload(db, row, payload, exercise, owner_id, *, sync=False):
    guard_legacy_update(row, payload)
    snapshot = getattr(payload, 'performance_snapshot', None)
    if snapshot is None:
        return
    from api.services.models import GymProfile, GymExerciseSetup
    context = snapshot.equipment_context
    if context.gym_profile_id is not None:
        gym = await db.scalar(select(GymProfile).where(GymProfile.id == context.gym_profile_id,
                                                     GymProfile.app_user_id == owner_id))
        if gym is None:
            raise HTTPException(404, 'Gym not found')
    if context.setup_id is not None:
        setup = await db.scalar(select(GymExerciseSetup).join(GymProfile, GymProfile.id == GymExerciseSetup.gym_id)
            .where(GymExerciseSetup.id == context.setup_id, GymProfile.app_user_id == owner_id,
                   GymExerciseSetup.exercise_id == exercise.exercise_id))
        if setup is None or setup.gym_id != context.gym_profile_id or setup.load_mode != context.load_mode:
            raise HTTPException(404, 'Setup not found')
    # Bands become available with Task 4. Never accept an unverified identity.
    for load in (snapshot.target.load if snapshot.target else None, snapshot.result.load):
        if load and load.band:
            raise HTTPException(404, 'Band not found')
    value = snapshot.model_dump(mode='json')
    if sync and value == row.performance_snapshot:
        return  # Exact acknowledged outbox replay is idempotent.
    if not enabled('P111_ACCEPT_TRACKING_V1' if sync else 'P111_TRACKING_ENABLED'):
        raise TrackingWriteConflict('tracking_disabled')
    # Validate revisions before the established analytics writer can mutate projections.
    if payload.expected_performance_revision != (row.performance_revision or 0):
        raise TrackingWriteConflict('tracking_revision_conflict')
    if (snapshot.profile.metric == 'reps' and snapshot.result.load and
            snapshot.result.load.mode in {'external_weight', 'bodyweight', 'added_weight', 'assistance_kg'}):
        from api.services.analytics.writes import apply_field, json_value
        if 'analytics_load_snapshot' in payload.model_fields_set:
            apply_field(row, payload, 'analytics_load_snapshot')
        elif row.performance_snapshot is None:
            row.analytics_load_snapshot = json_value(exercise.analytics_load_defaults)
    apply_tracking_update(row, snapshot, payload.expected_performance_revision)
