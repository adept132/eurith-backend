from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from uuid import UUID

import pytest
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.services.analytics.tracking import tracking_point
from api.services.analytics.tracking_records import tracking_record_frontier, tracking_record_history, record_scope_key
from api.services.analytics.types import RawSetFact

NOW = datetime(2026, 10, 31, tzinfo=timezone.utc)
BASE = json.loads((Path(__file__).parent / 'fixtures/p111_volume_golden.json').read_text())['cases'][0]['snapshot']

def snapshot(value=30, weight=20, metric='seconds', load=None, physical='carry'):
    data = deepcopy(BASE)
    data['profile'].update(metric=metric)
    data['equipment_context']['physical_key'] = physical
    load = load or {'mode': 'external_weight', 'weight_kg': weight}
    if load['mode'] != 'external_weight':
        data['profile'].update(load_family='bodyweight', weight_basis='body_components',
            allowed_modes=['assistance_kg', 'band_assistance', 'bodyweight', 'added_weight'])
    data['target'].update(metric=metric, value=value, load=deepcopy(load))
    data['result'].update(load=deepcopy(load), actual_reps=value if metric == 'reps' else None,
        actual_seconds=value if metric == 'seconds' else None, goal_met=True)
    return data

def row(snap=None, id=1, days=1, **changes):
    values = dict(workout_id=id, exercise_id=101, exercise_instance_id=id, set_id=id,
        set_number=1, exercise_order=1, started_at=NOW-timedelta(days=days, hours=1),
        finished_at=NOW-timedelta(days=days), gym_id=None, gym_label=None, setup_id=None,
        set_type='normal', is_completed=False, is_anomalous=False, weight_kg=999, reps=999,
        effort_level='medium', load_context={'schema_version':1,'model':'barbell','input_basis':'full'},
        session_context=None, is_deload=False, performance_snapshot=snap or snapshot())
    values.update(changes)
    return RawSetFact(**values)

def point(value=30, weight=20, id=1, days=1, **kw):
    return tracking_point(row(snapshot(value, weight, **kw), id=id, days=days))

def test_frontier_uses_all_compatible_history():
    old, new = point(50,24,1,400,metric='steps'), point(45,20,2,1,metric='steps')
    assert tracking_record_frontier([old,new]) == (old,)
    history = tracking_record_history([old,new], as_of=NOW)
    assert history['events'] == []
    a,b=point(20,24,3),point(40,20,4)
    assert set(p.set_uuid for p in tracking_record_frontier([a,b])) == {a.set_uuid,b.set_uuid}

def band(set_id=1, band_id=11, revision=1, position=0):
    return {'mode':'band_assistance','band':{'set_id':str(UUID(int=set_id)),
        'band_id':str(UUID(int=band_id)), 'order_revision':revision,'position':position,'label':'red'}}

def test_band_revision_does_not_manufacture_pr():
    a=point(30,id=1,days=3,load=band())
    changed=point(40,id=2,days=2,load=band(band_id=12,revision=2))
    another=point(50,id=3,days=1,load=band(set_id=2))
    result=tracking_record_history([a,changed,another],as_of=NOW)
    assert result['events']==[]
    assert 'incomparable_history' in result['reasons']
    # Reordering the same physical band cannot alter the load or create an event.
    same=point(30,id=2,load=band(revision=2,position=1))
    assert tracking_record_history([a,same],as_of=NOW)['events']==[]
    bw=point(30,id=4,load={'mode':'bodyweight'})
    added=point(30,id=5,days=0,load={'mode':'added_weight','weight_kg':5})
    assert tracking_record_frontier([a,bw,added]) == (added,)

def test_credited_target_has_explicit_source():
    snap=snapshot();snap['result']['actual_seconds']=None
    p=tracking_point(row(snap))
    assert p.dose.value==30 and p.dose.source=='credited_target'
    assert tracking_record_frontier([p])==(p,)
    snap['result']['goal_met']=False
    missed=tracking_point(row(snap))
    assert missed.dose.source=='unknown'
    assert tracking_record_frontier([missed])==()

@pytest.mark.parametrize('changes',[{'set_type':'warmup'},{'set_type':'drop'}, {'parent_set_id':9},{'is_anomalous':True}])
def test_only_working_roots_enter_native_series(changes):
    assert tracking_point(row(**changes)) is None

def test_future_is_not_frontier_or_event():
    old,future=point(30,id=1),point(99,id=2,days=-1)
    result=tracking_record_history([old,future],as_of=NOW)
    assert result['frontier']==(old,) and result['events']==[]

def test_same_band_improvement_works_but_unknown_revisions_do_not_reset_frontier():
    a=point(30,id=1,days=4,load=band())
    unknown=point(50,id=2,days=3,load=band(band_id=12,revision=2))
    b=point(40,id=3,days=2,load=band())
    assert tracking_record_history([a,unknown,b],as_of=NOW)['events']==[]
    assert record_scope_key(101,'all')==record_scope_key(101,'all')
    assert record_scope_key(101,'all')!=record_scope_key(101,'unknown')

def test_confirmed_historical_order_and_assistance_direction():
    orders={(UUID(int=1),1):(UUID(int=11),UUID(int=12))}
    strong=point(30,id=1,days=3,load=band(band_id=12,position=1))
    weak=point(30,id=2,days=2,load=band())
    assert tracking_record_frontier([strong,weak],orders=orders)==(weak,)
    assert tracking_record_history([strong,weak],as_of=NOW,orders=orders)['events']==[weak]
    assisted=point(30,id=3,load={'mode':'assistance_kg','assistance_kg':10})
    easier=point(30,id=4,load={'mode':'assistance_kg','assistance_kg':20})
    assert tracking_record_frontier([assisted,easier])==(assisted,)

def test_nontransitive_band_comparison_retains_all_dominating_evidence():
    orders={(UUID(int=1),1):(UUID(int=11),UUID(int=12))}
    a=point(50,id=1,days=4,load=band(band_id=12,position=1))
    b=point(60,id=2,days=3,load=band())
    c=point(40,id=3,days=2,load=band(band_id=12,revision=2))
    # Same physical band in another revision is dominated by its original fact.
    assert c not in tracking_record_frontier([a,b,c],orders=orders)

def test_unknown_load_never_supplies_record_basis():
    snap=snapshot();snap['result']['load']=None
    p=tracking_point(row(snap))
    assert tracking_record_frontier([p])==()

def test_actual_load_comparison_is_independent_of_assignment():
    snap=snapshot(30);snap['target']['load']['weight_kg']=10
    p=tracking_point(row(snap))
    assert p.load.weight_kg==20

@pytest.mark.parametrize('uuids', [(str(UUID(int=11)),str(UUID(int=22))), (str(UUID(int=22)),str(UUID(int=11)))])
def test_equal_finish_time_events_follow_workout_set_order_not_uuid(uuids):
    first=tracking_point(row(snapshot(30),id=10,workout_id=1,exercise_instance_id=1,set_number=1,set_uuid=uuids[0]))
    second=tracking_point(row(snapshot(40),id=20,workout_id=1,exercise_instance_id=1,set_number=2,set_uuid=uuids[1]))
    # Explicit repository chronology must also survive callers reversing a list.
    records=tracking_record_history([second,first],as_of=NOW)
    assert records['baselines']==[first]
    assert records['events']==[second]

@pytest.mark.parametrize('uuids', [(str(UUID(int=11)),str(UUID(int=22))), (str(UUID(int=22)),str(UUID(int=11)))])
def test_equal_achievement_frontier_keeps_first_set_regardless_uuid(uuids):
    first=tracking_point(row(id=10,workout_id=1,exercise_instance_id=1,set_number=1,set_uuid=uuids[0]))
    second=tracking_point(row(id=20,workout_id=1,exercise_instance_id=1,set_number=2,set_uuid=uuids[1]))
    assert tracking_record_frontier([second,first])==(first,)


RECORDS_GOLDEN = json.loads((Path(__file__).parent/'fixtures/p111_records_golden.json').read_text())

def test_numeric_fast_path_matches_all_pairs_including_ties_and_order(monkeypatch):
    import random
    from api.services.analytics import tracking_records as module
    rng=random.Random(22)
    for mode in ('external_weight','assistance_kg','added_weight','bodyweight'):
        points=[]
        for i in range(80):
            weight=rng.randrange(0,10)
            load={'mode':mode}
            if mode=='assistance_kg': load['assistance_kg']=weight
            elif mode!='bodyweight': load['weight_kg']=weight
            points.append(point(rng.randrange(1,20),id=i+1,days=rng.randrange(0,5),load=load))
        fast=tracking_record_history(points,as_of=NOW)
        with monkeypatch.context() as scoped:
            scoped.setattr(module,'_numeric_axes',lambda points:None)
            original=tracking_record_history(points,as_of=NOW)
        assert fast==original

@pytest.mark.parametrize('case', RECORDS_GOLDEN['cases'], ids=lambda c:c['name'])
def test_shared_record_expected_cases(case):
    from api.services.analytics.tracking_records import TrackingRecordPoint
    from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingLoad, ResolvedDose
    points = [TrackingRecordPoint(**{**p,
        'context':TrackingSetSnapshot.model_validate(p['context']),
        'load':TrackingLoad.model_validate(p['load']) if p['load'] else None,
        'dose':ResolvedDose.model_validate(p['dose']),
        'at':datetime.fromisoformat(p['at'].replace('Z','+00:00')),
        'chronology':tuple(p.get('chronology',()))}) for p in case['points']]
    orders={(UUID(o['set_id']),o['order_revision']):tuple(UUID(i) for i in o['band_ids']) for o in case['band_orders']}
    result=tracking_record_history(points,as_of=datetime.fromisoformat(case['as_of'].replace('Z','+00:00')),orders=orders)
    assert [p.set_uuid for p in result['frontier']]==case['expectedFrontierIds']
    for key in ('events','baselines'):
        assert [p.set_uuid for p in result[key]]==case[key]
    assert list(result['reasons'])==case['reasons']
