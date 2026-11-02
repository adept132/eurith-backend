"""Validate transported plan metadata before any destructive row rewrite."""
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import select
from api.services.models import GymExerciseSetup, GymProfile
from api.services.replacements.context import _owned_exercise
from api.services.exercise_tracking.writes import validate_tracking_defaults_owner

async def validate_plan_configuration(db, owner_id, rows, gym_id=None):
    for row in rows:
        exercise = await _owned_exercise(db, owner_id, row.exercise_id)
        await validate_tracking_defaults_owner(db, row.tracking_prescription, row.exercise_id, owner_id)
        if row.setup_id is not None:
            setup = await db.scalar(select(GymExerciseSetup).join(GymProfile, GymProfile.id == GymExerciseSetup.gym_id).where(
                GymExerciseSetup.id == row.setup_id, GymProfile.app_user_id == owner_id,
                GymExerciseSetup.exercise_id == row.exercise_id, GymExerciseSetup.deleted_at.is_(None),
                GymProfile.deleted_at.is_(None)))
            source = 'user' if exercise.app_user_id is not None else 'global'
            if setup is None or setup.exercise_source != source or setup.load_mode != row.load_mode:
                raise HTTPException(404, 'Setup not found')
            if gym_id is not None and gym_id != setup.gym_id:
                raise HTTPException(409, 'Plan equipment belongs to another gym')
            gym_id = setup.gym_id
        elif row.load_mode is not None:
            raise HTTPException(422, 'Machine mode requires a setup')
        snapshot = row.load_snapshot or {}
        for key, expected in [('gym_id', gym_id), ('setup_id', row.setup_id), ('mode', row.load_mode)]:
            if snapshot.get(key) is not None and str(snapshot[key]) != str(expected):
                raise HTTPException(409, 'Load snapshot context mismatch')
        if row.load_snapshot is not None and row.setup_id is None:
            raise HTTPException(422, 'Machine snapshot requires a setup')
    return gym_id
