import json
from pathlib import Path
from dataclasses import replace
import pytest
from api.services.progression.types import SchemeContext, ExerciseHistory, ProgressionState, SessionFact, SetFact, Prescription, SetPrescription
from api.services.progression.metric_types import MetricContext

def legacy():
    prior=Prescription(scheme='double',sets=(SetPrescription(1,40,8,12,2,'normal'),),reason_code='progressed',reason_text='test')
    history=ExerciseHistory(exercise_id=1,sessions=(SessionFact(session_id=1,finished_at=None,prescription=prior,
        sets=(SetFact(1,40,12,2),)),))
    return SchemeContext(history=history, state=ProgressionState(),
        last_outcome=None, target_sets=3, rep_min=6, rep_max=12,
        rep_range_source='plan', target_rir=2)

def metric():
    cases=json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())['progression']
    return MetricContext.model_validate(cases[0]['context'])

@pytest.mark.parametrize('override', ['double','e1rm_factor','fixed_increment','percent_1rm'])
def test_legacy_scheme_dispatch_is_unchanged(override):
    from api.services.progression.dispatch import plan_tracking_exercise
    from api.services.progression.engine import plan_exercise
    assert plan_tracking_exercise(legacy(), None, override).to_dict() == plan_exercise(legacy(), override).to_dict()

def test_incompatible_override_is_not_applied():
    from api.services.progression.dispatch import plan_tracking_exercise
    ctx=metric()
    assert plan_tracking_exercise(legacy(),ctx,'percent_1rm').scheme == 'metric_position'
    assert plan_tracking_exercise(legacy(),ctx,'double') == plan_tracking_exercise(legacy(),ctx,None)

def test_added_bodyweight_is_metric_position():
    from api.services.progression.dispatch import plan_tracking_exercise
    cases=json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())['progression']
    ctx=MetricContext.model_validate(next(c['context'] for c in cases if c['name']=='added_to_bw'))
    assert plan_tracking_exercise(legacy(),ctx,'double').scheme=='metric_position'

def test_no_basis_is_not_range_minimum():
    from api.services.progression.dispatch import plan_tracking_exercise
    ctx=metric().model_copy(update={'history': (), 'retained_targets': {}})
    result=plan_tracking_exercise(legacy(),ctx,None)
    assert result.reason_code == 'no_basis'
    assert all(s.target is None for s in result.sets)

def test_metric_is_not_projected_as_repetitions():
    from types import SimpleNamespace
    from api.services.progression.dispatch import plan_tracking_exercise
    from api.services.progression.repository import persist_prescription
    row=SimpleNamespace(prescription=None, exercise_id=1, tracking_defaults=None)
    p=plan_tracking_exercise(legacy(),metric(),None)
    persist_prescription(row,p)
    assert row.prescription['rules_version']=='p1-11-v1'
    assert row.recommended_rep_min is None
    original=row.prescription
    persist_prescription(row,p.model_copy(update={'sets': ()}))
    assert row.prescription == original


@pytest.mark.parametrize('bad', [
    {'retained_targets': {'not-an-ordinal': {}}},
    {'retained_targets': {'0': {}}},
    {'range': {'minimum': 40, 'maximum': 20, 'increment': 5}},
    {'equipment': {'context': {}}},
    {'equipment': {'context': {'physical_key': 'test'}, 'inventory': {'load_values': ['bad']}}},
])
@pytest.mark.parametrize('boundary', ['plan', 'routine', 'workout', 'history'])
def test_tracking_configuration_rejected_at_write_boundary(boundary, bad):
    from pydantic import ValidationError
    from api.schemas.plan import PlanExerciseCreate
    from api.schemas.workout_routines import WorkoutRoutineExerciseWrite
    from api.schemas.workouts import AddWorkoutExerciseRequest
    from api.schemas.workout_history import WorkoutHistoryExerciseDraft
    models={
        'plan': (PlanExerciseCreate,dict(exercise_id=1,order_index=0,fatigue_tier=2,primary_muscle='back',tracking_prescription=bad)),
        'routine': (WorkoutRoutineExerciseWrite,dict(exercise_id=1,order_index=0,target_sets=1,set_kinds=['normal'],tracking_prescription=bad)),
        'workout': (AddWorkoutExerciseRequest,dict(exercise_id=1,tracking_defaults=bad)),
        'history': (WorkoutHistoryExerciseDraft,dict(client_uuid='test',exercise_id=1,order_index=0,tracking_defaults=bad)),
    }
    model,payload=models[boundary]
    with pytest.raises(ValidationError):
        model.model_validate(payload)


@pytest.mark.parametrize('value', [None, {}, {'range': {'minimum': 20, 'maximum': None, 'increment': 5}}])
def test_nullable_and_empty_configuration_roundtrip(value):
    from api.schemas.plan import PlanExerciseCreate
    from api.schemas.workout_routines import WorkoutRoutineExerciseWrite
    from api.schemas.workouts import AddWorkoutExerciseRequest
    from api.schemas.workout_history import WorkoutHistoryExerciseDraft
    cases=[
        (PlanExerciseCreate,'tracking_prescription',dict(exercise_id=1,order_index=0,fatigue_tier=2,primary_muscle='back')),
        (WorkoutRoutineExerciseWrite,'tracking_prescription',dict(exercise_id=1,order_index=0,target_sets=1,set_kinds=['normal'])),
        (AddWorkoutExerciseRequest,'tracking_defaults',dict(exercise_id=1)),
        (WorkoutHistoryExerciseDraft,'tracking_defaults',dict(client_uuid='test',exercise_id=1,order_index=0)),
    ]
    for model,field,payload in cases:
        assert model.model_validate(dict(payload,**{field:value})).model_dump(mode='json')[field]==value


@pytest.mark.asyncio
@pytest.mark.parametrize('maximum,expected', [('omitted',None),(None,None),(60,60)])
async def test_unweighted_hold_default_has_no_implicit_ceiling(maximum,expected):
    from types import SimpleNamespace
    from api.services.progression.metric_repository import build_metric_context
    ctx=metric()
    profile=ctx.profile.model_copy(update={'metric':'seconds','load_family':'bodyweight',
        'allowed_modes':('bodyweight',),'weight_basis':'none'})
    config={} if maximum=='omitted' else {'range':{'minimum':20,'maximum':maximum,'increment':5}}
    exercise=SimpleNamespace(exercise=SimpleNamespace(tracking_profile=profile.model_dump(mode='json')),
        exercise_id=1,tracking_defaults=config,target_sets=1,recommended_rir=2)
    result=await build_metric_context(None,exercise,1,history_batch={})
    assert result.range.maximum==expected
