from types import SimpleNamespace as NS
from dataclasses import asdict
import pytest
from api.schemas.plan import GenerateConfig
from api.services.exercise_selection_engine import SelectionConfig, select_exercises, is_axial
from api.services.plan_generator_service import filter_tracking_pool
from api.services.plan_duration import tracking_set_execution_seconds
from tests.test_select_exercises import ex


def tracked(i, metric='seconds', requirements=()):
    e = ex(i, 'Грудь', equip_=())
    e.tracking_profile = {'metric': metric, 'equipment_requirements': requirements, 'implement_count': 1}
    return e


def test_default_pool_keeps_baseline_selection():
    pool = [ex(i, 'Грудь') for i in range(1, 8)]
    expected = select_exercises({'chest': 8}, pool, None, [], SelectionConfig(seed=18))
    filtered = filter_tracking_pool(pool + [tracked(99)], ['reps'], None, ())
    assert filtered == pool
    assert select_exercises({'chest': 8}, filtered, None, [], SelectionConfig(seed=18)) == expected


def test_enabling_metric_is_permission_not_quota():
    assert GenerateConfig().allowed_tracking_metrics == ['reps']
    pool = [ex(1, 'Грудь')]
    assert filter_tracking_pool(pool, ['reps', 'seconds', 'steps'], None, ()) == pool


def test_gate_checks_kit_even_without_named_gym():
    pool = [tracked(1, 'steps', ['sled']), tracked(2, 'seconds', ['mystery']), tracked(3, 'reps', ['band'])]
    assert filter_tracking_pool(pool, ['reps','seconds','steps'], None, ()) == []
    band = NS(deleted_at=None, bands=[NS(deleted_at=None)])
    assert filter_tracking_pool(pool, ['reps'], None, [band]) == [pool[2]]


def test_pair_counts_are_required():
    e = tracked(1, 'steps', {'all_of':[{'any_of':[{'code':'dumbbell','count':2}]}]})
    assert filter_tracking_pool([e], ['steps'], NS(equipment=['dumbbell'], equipment_counts={}, implements=[]), ()) == []


def test_new_variants_do_not_add_diversity_bonus():
    from api.services.exercise_selection_engine import diversity_score
    e = tracked(1)
    e.action = 'hold'; e.vector = 'not_applicable'
    assert diversity_score(e, set(), set()) == 0
    e.catalog_key = 'wall_sit'
    e.action = 'squat'; e.fatigue_tier = 1
    # Metadata is looked up by stable catalog key, never inferred from a static squat.
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    e.catalog_key = next(c.catalog_key for c in load_tracking_catalog() if c.profile.execution_kind == 'static' and c.action == 'squat')
    assert not is_axial(e)


def test_tracking_duration_has_explicit_uncertainty():
    assert tracking_set_execution_seconds({'metric':'seconds'}, NS(value=31)).seconds == 31
    assert not tracking_set_execution_seconds({'metric':'seconds'}, NS(value=31)).approximate
    assert tracking_set_execution_seconds({'metric':'seconds'}, None).approximate
    assert tracking_set_execution_seconds({'metric':'steps'}, NS(value=40)).approximate

def test_duration_uses_metric_in_single_exercise_block():
    from api.services.plan_duration import estimate_duration_seconds, DurationConfig
    from api.services.exercise_selection_engine import SelectedExercise
    e = tracked(1)
    row = SelectedExercise(1,'hold',2,0,None,2,'Грудь',None)
    # setup 30 + startup 90 + 2 * estimated hold 40 + rest 120
    assert estimate_duration_seconds([row],{1:e},DurationConfig()) == 320


def test_current_inventory_assembly_uses_exact_pairs_and_selected_assistance_scale():
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    from uuid import uuid4
    catalog=load_tracking_catalog()
    carry=NS(tracking_profile=next(c.profile.model_dump(mode='json') for c in catalog if c.profile.weight_basis=='per_implement' and c.profile.implement_count==2))
    gym=NS(id=uuid4(),implements=[{'code':'dumbbell','weight':24,'unit':'kg','count':2},{'code':'dumbbell','weight':26,'unit':'kg','count':1}],discs=[])
    result=assemble_tracking_defaults(carry,gym)
    assert [l['weight_kg'] for l in result['equipment']['loads']]==[24]
    assert result['retained_targets']=={}
    assisted=NS(tracking_profile=next(c.profile.model_dump(mode='json') for c in catalog if 'assistance_kg' in c.profile.allowed_modes))
    setup=NS(id=uuid4(),load_mode='stack',loading_sides=1,plate_inventory=None)
    previous={'equipment':{'context':{'setup_id':str(setup.id)},'inventory':{'load_values':[10,20,30],'step_unit':'lb'}}}
    result=assemble_tracking_defaults(assisted,gym,previous=previous,setup=setup)
    assert [l['assistance_kg'] for l in result['equipment']['loads'] if l['mode']=='assistance_kg']==[4.5359237,9.0718474,13.6077711]
    assert result['equipment']['context']['physical_key']==f'setup:{setup.id}'

def test_assistance_selects_owned_exercise_specific_setup():
    from api.services.gym_selection import eligible_for_gym
    from uuid import uuid4
    e=tracked(7,'reps',['assisted_machine']);e.equipment_needed=['assisted_machine'];e.app_user_id=None
    e.tracking_profile['allowed_modes']=['assistance_kg']
    gid,sid=uuid4(),uuid4()
    gym=NS(id=gid,equipment=['assisted_machine'])
    setup=NS(id=sid,gym_id=gid,exercise_source='global',exercise_id=7,deleted_at=None,is_available=True,is_preferred=True,load_mode='stack')
    assert not eligible_for_gym(e,gym,[],['stack']).eligible
    assert eligible_for_gym(e,gym,[setup],['stack']).setup_id==sid

def test_setup_finite_scale_is_a_validated_optional_extension():
    from api.schemas.gym_profiles import GymExerciseSetupPayload
    from uuid import uuid4
    base=dict(id=uuid4(),is_available=True,is_preferred=True,step_value=5,step_unit='kg',loading_sides=1,weight_basis='displayed',expected_revision=0)
    value=GymExerciseSetupPayload(**base,load_values=[30,10,20,10])
    assert value.load_values==[10,20,30]
    for invalid in [[-1],[float('inf')],[True]]:
        with pytest.raises(ValueError): GymExerciseSetupPayload(**base,load_values=invalid)

def test_replacement_does_not_transfer_metric_assignment():
    from api.services.commands.executor import apply_inplace
    from api.services.commands.schema import Command, CommandType
    row={'exercise_id':1,'fatigue_tier':2,'primary_muscle':'Грудь','tracking_prescription':{'retained_targets':{'1':{'value':30}}},'tracking_metric':'seconds'}
    result,_=apply_inplace([row],Command(type=CommandType.REPLACE_EXERCISE,params={'from_exercise_id':1,'to':{'exercise_id':2,'name':'new'}}))
    assert not result[0].get('tracking_prescription')

def test_seeded_legacy_golden_before_tracking_gate():
    # Captured from bf82999 using the unchanged fixture, seed and budget.
    pool=[ex(i,'Грудь',tier=(i%3)+1,vector=None if i%2 else 'horizontal') for i in range(1,10)]
    result=select_exercises({'chest':10},pool,None,[],SelectionConfig(seed=18))
    assert [(e.exercise_id,e.sets) for e in result]==[(9,4),(4,3),(5,3)]

def test_selected_plate_inventory_keeps_unit_and_explicit_empty():
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from uuid import uuid4
    e=NS(tracking_profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.profile.weight_basis=='plates_only'))
    gym=NS(id=uuid4(),implements=[],discs=[{'weight':10,'count':1,'unit':'kg'}])
    setup=NS(id=uuid4(),load_mode='plate_loaded',loading_sides=1,step_unit='lb',plate_inventory=[{'weight':5,'count':1}])
    result=assemble_tracking_defaults(e,gym,setup=setup)
    assert [l['weight_kg'] for l in result['equipment']['loads']]==[0,2.26796185]
    setup.plate_inventory=[]
    assert [l['weight_kg'] for l in assemble_tracking_defaults(e,gym,setup=setup)['equipment']['loads']]==[0]

def test_duration_preserves_explicit_target_when_fitting_preview():
    from api.services.plan_duration import fit_to_duration, DurationConfig
    from api.services.exercise_selection_engine import SelectedExercise
    e=tracked(1)
    row=SelectedExercise(1,'hold',2,0,None,2,'Грудь',None)
    row.tracking_prescription={'retained_targets':{'1':{'value':31}}}
    assert fit_to_duration([row],{1:e},None,DurationConfig()).estimated_seconds==311

def test_duration_uses_each_working_position_seconds_target():
    from api.services.plan_duration import estimate_duration_seconds, DurationConfig
    from api.services.exercise_selection_engine import SelectedExercise
    row=SelectedExercise(1,'hold',2,0,None,2,'Грудь',None,{'retained_targets':{'1':{'value':20},'2':{'value':60}}})
    assert estimate_duration_seconds([row],{1:tracked(1)},DurationConfig())==320
