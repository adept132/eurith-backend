import json
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from pathlib import Path
from uuid import UUID
import pytest
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.schemas.analytics_context import BodyMassSnapshot
from api.services.fatigue.regional import regional_impulse, aggregate_regional, RegionalReference
from api.services.fatigue.params import DEFAULT_REGIONAL_PARAMS

G = json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())
AT = datetime(2026, 10, 1, tzinfo=timezone.utc)

def snapshot(metric='seconds', amount=30, weight=20, basis='total', count=None, mode='external_weight'):
    s = deepcopy(G['valid']['success_30']['snapshot'])
    family = 'bodyweight' if mode in ('bodyweight','assistance_kg') else 'external'
    s['profile'].update(metric=metric, load_family=family, allowed_modes=[mode], weight_basis=basis, implement_count=count)
    s['profile']['regional_profile'] = dict(known=True, regions={'shoulder':1}, source='test-verified', revision=1)
    load = dict(mode=mode)
    if mode=='external_weight': load['weight_kg']=weight
    if mode=='assistance_kg': load['assistance_kg']=weight
    s['target'].update(metric=metric,value=amount,load=load)
    s['result'].update(load=load, actual_seconds=amount if metric=='seconds' else None, actual_reps=amount if metric=='reps' else None, goal_met=True)
    return TrackingSetSnapshot.model_validate(s)

def reference(value=40, source='catalog:p1-11-fatigue-v1:sled', at=AT):
    return RegionalReference(value, source, at, None, 'p1-11-fatigue-v1', 'test')

def calc(s, ref=None, mass=None, **kw):
    s=s.model_copy(update={'equipment_context':s.equipment_context.model_copy(update={'physical_key':'test'})})
    return regional_impulse(s,s.profile.regional_profile,ref,mass,observed_at=AT,**kw)[0]

@pytest.mark.parametrize('metric,amount,weight,basis,count,mode,ref,mass,expected',[
 ('seconds',30,20,'total',None,'external_weight',20,None,1),
 ('seconds',35,20,'total',None,'external_weight',20,None,1.166667),
 ('steps',30,20,'per_implement',2,'external_weight',40,None,1),
 ('steps',30,24,'per_implement',2,'external_weight',40,None,1.1),
 ('steps',35,24,'per_implement',2,'external_weight',40,None,1.283333),
 ('steps',30,0,'plates_only',None,'external_weight',40,None,.5),
 ('steps',30,50,'plates_only',None,'external_weight',40,None,1.125),
 ('reps',10,30,'body_components',None,'assistance_kg',60,80,.833333),
 ('reps',10,10,'body_components',None,'assistance_kg',60,80,1.166667),
 ('reps',10,0,'body_components',None,'bodyweight',60,80,1.333333),
])
def test_cu_numeric_examples(metric,amount,weight,basis,count,mode,ref,mass,expected):
    s=snapshot(metric,amount,weight,basis,count,mode)
    body=BodyMassSnapshot(weight_kg=mass,measured_on=AT.date(),source='manual',captured_at=AT) if mass else None
    o=calc(s,reference(ref),body,load_context={'schema_version':1,'model':'bodyweight','input_basis':'body_components'})
    assert o.value_cu == pytest.approx(expected,abs=1e-6)
    assert o.intensity_known and o.profile_known

def test_unknown_dose_and_empty_sled():
    empty_sled=calc(snapshot('steps',30,0,'plates_only'),reference())
    s=snapshot().model_dump();s['result'].update(actual_seconds=None,goal_met=False)
    unknown_duration=calc(TrackingSetSnapshot.model_validate(s),reference(20))
    assert empty_sled.value_cu == pytest.approx(.5) and unknown_duration.value_cu is None
    assert (unknown_duration.lower_cu,unknown_duration.upper_cu)==(0,1)
    assert unknown_duration.upper_open
    assert calc(snapshot('steps',30,0,'plates_only')).value_cu is None

def test_reference_ignores_current_goal_and_rejects_future_capture():
    s=snapshot();o=calc(s,reference(20))
    changed=s.model_copy(update={'target':s.target.model_copy(update={'value':90})})
    assert calc(changed,reference(20))==o
    future=reference(20,'first_observation',AT+timedelta(days=1))
    assert calc(s,future).value_cu is None
    assert calc(s,reference(20,at=AT-timedelta(days=1))).value_cu==o.value_cu

def test_unknown_profile_not_zero_and_no_fullbody_guess():
    s=snapshot().model_dump();s['profile']['regional_profile'].update(known=False,regions={})
    assert all(o.value_cu is None and not o.profile_known for o in regional_impulse(TrackingSetSnapshot.model_validate(s),None,None,None))
    bw=snapshot('reps',10,0,'body_components',mode='bodyweight')
    assert calc(bw,reference(60)).scale=='standard_exposure'
    assert not calc(bw,reference(60)).intensity_known

def test_band_change_keeps_history_but_not_intensity_comparison():
    observations=[]
    for nominal in (10,100):
        s=snapshot('reps',10).model_dump();s['profile'].update(load_family='band_resistance',allowed_modes=['band_resistance'],weight_basis='none')
        load={'mode':'band_resistance','band':dict(set_id=str(UUID(int=1)),band_id=str(UUID(int=nominal)),order_revision=1,position=0,label='band',nominal_max_kg=nominal)}
        s['target']['load']=load;s['result']['load']=load
        observations.append(calc(TrackingSetSnapshot.model_validate(s)))
    assert [o.value_cu for o in observations]==[1,1]
    assert all(not o.intensity_known and o.scale=='standard_exposure' for o in observations)
    assert aggregate_regional([(AT,o) for o in observations],AT)[0].value_cu==2

def test_decay_separate_from_sum_and_intervals_preserved():
    s=snapshot().model_dump();s['result'].update(actual_seconds=None,goal_met=False)
    unknown=calc(TrackingSetSnapshot.model_validate(s),reference(20));known=calc(snapshot(),reference(20))
    import math
    o=aggregate_regional([(AT,known),(AT,unknown)],AT+timedelta(hours=84))[0]
    assert o.value_cu is None
    assert o.lower_cu==pytest.approx(math.exp(-1)) and o.upper_cu==pytest.approx(2*math.exp(-1))
    assert o.upper_open
    assert aggregate_regional([(AT+timedelta(days=1),known)],AT)==()

def test_effort_does_not_multiply_c_and_rho_sensitivity():
    s=snapshot('steps',30,50,'plates_only');o=calc(s,reference())
    assert calc(s.model_copy(update={'result':s.result.model_copy(update={'effort_level':'max','effort_source':'user'})}),reference()).value_cu==o.value_cu
    for rho,expected in ((.25,1.0625),(.5,1.125),(.75,1.1875)):
        assert calc(s,reference(),params=replace(DEFAULT_REGIONAL_PARAMS,rho=rho)).value_cu==expected


def test_catalog_sled_prior_is_explicit_versioned_scoped_and_not_progression():
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.fatigue.regional_repository import sled_catalog_reference
    entries={e.catalog_key:e for e in load_tracking_catalog()}
    for key in ('sled_push','sled_drag'):
        prior=entries[key].regional_reference
        assert prior.value_kg==40 and prior.model_version=='p1-11-fatigue-v1'
        assert prior.metric=='steps' and prior.weight_basis=='plates_only'
        assert prior.source and prior.observed_at
        assert sled_catalog_reference(key,'sled:1').value_kg==40
    assert sled_catalog_reference('farmer_carry','sled:1') is None
    assert sled_catalog_reference('sled_push','sled:1','future-v2') is None


def test_golden_c_examples_exact_fixture_parity():
    assert len(G['regional'])==10
    for case in G['regional']:
        s=TrackingSetSnapshot.model_validate(case['snapshot'])
        mass=BodyMassSnapshot.model_validate(case['body_mass']) if case['body_mass'] else None
        ref=RegionalReference(case['reference_kg'],'catalog:golden',AT,None,'p1-11-fatigue-v1',s.equipment_context.physical_key)
        o=regional_impulse(s,s.profile.regional_profile,ref,mass,load_context=case['load_context'])[0]
        assert o.value_cu==pytest.approx(case['value_cu'],abs=1e-6)


def test_unbounded_unknown_stays_unbounded_and_skips_have_no_event():
    s=snapshot().model_dump();s['result'].update(actual_seconds=None,goal_met=None)
    unknown=calc(TrackingSetSnapshot.model_validate(s),reference(20))
    o=aggregate_regional([(AT,unknown),(AT,calc(snapshot(),reference(20)))],AT)[0]
    assert o.value_cu is None and o.upper_cu is None
    for state in ('pending','skipped'):
        s['result']={'state':state}
        parsed=TrackingSetSnapshot.model_validate(s)
        assert regional_impulse(parsed,parsed.profile.regional_profile,reference(),None)==()


def test_context_version_and_nonpositive_mass_are_unavailable():
    s=snapshot()
    for ref in (replace(reference(20),physical_key='another-machine'),replace(reference(20),model_version='old')):
        assert calc(s,ref).value_cu is None
    s=snapshot('reps',10,90,'body_components',mode='assistance_kg')
    mass=BodyMassSnapshot(weight_kg=80,measured_on=AT.date(),source='manual',captured_at=AT)
    assert calc(s,reference(60),mass,load_context={'schema_version':1,'model':'bodyweight','input_basis':'body_components'}).value_cu is None


def test_unknown_region_identifier_cannot_manufacture_all_zero_profile():
    s=snapshot().model_dump();s['profile']['regional_profile']['regions']={'shoulders':1}
    with pytest.raises(ValueError,match='Unknown regional'):
        calc(TrackingSetSnapshot.model_validate(s),reference(20))


def test_reference_load_uses_canonical_actual_and_saved_model():
    from api.services.fatigue.regional import reference_load_kg
    assert reference_load_kg(snapshot('steps',30,24,'per_implement',2),None)==48
    assert reference_load_kg(snapshot('steps',30,0,'plates_only'),None)==0
    s=snapshot('reps',10,30,'body_components',mode='assistance_kg')
    mass=BodyMassSnapshot(weight_kg=80,measured_on=AT.date(),source='manual',captured_at=AT)
    assert reference_load_kg(s,mass) is None
    assert reference_load_kg(s,mass,load_context={'schema_version':1,'model':'bodyweight','input_basis':'body_components'})==50
