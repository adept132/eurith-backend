from uuid import uuid4
import pytest
from api.schemas.plan import PlanExerciseCreate, GeneratedExerciseOut
from api.services.replacements.service import factual

def test_plan_wire_preserves_open_range_physical_and_generator_scheme():
    row=dict(exercise_id=1,order_index=0,target_sets=4,fatigue_tier=3,primary_muscle='Chest',override_reps='6+',override_rir=0,progression_scheme='double',load_mode='stack',setup_id=str(uuid4()),load_snapshot={'gym_id':str(uuid4())})
    saved=PlanExerciseCreate(**row).model_dump(mode='json')
    assert all(saved[k]==row[k] for k in ('override_reps','override_rir','load_mode','setup_id','load_snapshot'))
    assert GeneratedExerciseOut(name='Example',**row).model_dump()['progression_scheme']=='double'

@pytest.mark.parametrize('raw',[{'performance_snapshot':{'result':{'state':'skipped'}}},{'warmup_snapshot':{'manually_edited':True}}])
def test_retention_preserves_user_intent(raw):
    assert factual(raw)

def test_fixed_remaining_quota_even_without_prior_trim():
    from dataclasses import replace
    from tests.test_replacement_assignment import inputs
    from api.services.progression.types import ExerciseHistory,SessionFact,SetFact
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs();slot.update(remaining_sets=4,volume_adapted=False)
    ctx=replace(ctx,history=ExerciseHistory(2,(SessionFact(1,None,None,(SetFact(1,40,8,2),)),)),readiness_level='caution',readiness_source='global')
    result=assignment_from_context(ctx,2,slot,context)
    assert result['target_sets']==len(result['prescription']['sets'])==4


def test_shared_retention_cases():
    import json
    from pathlib import Path
    for case in json.loads((Path(__file__).parent/'fixtures/final_retention.json').read_text()):
        assert bool(factual(case['row'])) == case['retained'], case['name']
