from types import SimpleNamespace as S
import pytest
from fastapi import HTTPException
from api.schemas.plan import PlanExerciseCreate


def endpoint_and_request():
    import firebase_admin
    if not firebase_admin._apps:
        firebase_admin.initialize_app(options={'projectId': 'planning-unit-tests'})
    from api.routers.plans import estimate_manual_plan_duration
    from api.schemas.plan import PlanDurationRequest
    return estimate_manual_plan_duration, PlanDurationRequest


class Database:
    def __init__(self, rows):
        self.rows = rows
        self.query = None
    async def execute(self, query):
        self.query = query
        return S(scalars=lambda: S(all=lambda: self.rows))
    async def commit(self):
        raise AssertionError('Duration estimation must not write data')
    def add(self, value):
        raise AssertionError('Duration estimation must not write data')


def exercise(sets=3):
    return PlanExerciseCreate(exercise_id=1, order_index=0, target_sets=sets,
                              fatigue_tier=3, primary_muscle='wrong', override_reps='8-12')


@pytest.mark.asyncio
@pytest.mark.parametrize('sets, expected', [(3, 546), (20, 3470)])
async def test_manual_duration_uses_catalog_tier_and_actual_reps_without_trimming(sets, expected):
    endpoint, Request = endpoint_and_request()
    # Use the real catalog model: draft-facing primary_muscle/secondary_muscle
    # are not attributes of an Exercise row.
    from api.services.models import Exercise
    db = Database([Exercise(id=1, name='Press', fatigue_tier=2, main_muscle_group='Грудь',
                            secondary_muscle_groups=['Трицепс'], equipment_needed=['dumbbell'], tracking_profile={'metric': 'reps'})])
    result = await endpoint(Request(exercises=[exercise(sets)], config={'timer_mode': 'fixed', 'fixed_rest_seconds': 120}), db, S(id=5))
    assert result['estimated_duration_seconds'] == expected
    assert result['approximate'] is True
    assert exercise(sets).target_sets == sets
    # Availability must be checked at the query, not via client-provided metadata.
    query = str(db.query)
    assert 'exercises.source' in query and 'exercises.app_user_id' in query


@pytest.mark.asyncio
async def test_unavailable_or_other_owners_exercise_is_not_estimated():
    endpoint, Request = endpoint_and_request()
    with pytest.raises(HTTPException) as error:
        await endpoint(Request(exercises=[exercise()]), Database([]), S(id=5))
    assert error.value.status_code == 400


def test_fixed_rest_supports_the_same_ten_second_minimum_as_settings():
    _, Request = endpoint_and_request()
    assert Request(exercises=[exercise()], config={'timer_mode': 'fixed', 'fixed_rest_seconds': 10}).config.fixed_rest_seconds == 10
