import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
import pytest
from api.services.volume import measure
from api.schemas.exercise_tracking import TrackingSetSnapshot

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/p111_volume_golden.json').read_text())

@pytest.mark.parametrize('case', FIXTURE['cases'])
def test_failed_attempt_counts_once_for_all_metrics(case):
    snapshot = TrackingSetSnapshot.model_validate(case['snapshot'])
    assert getattr(measure, 'is_working_attempt', lambda *a: False)(snapshot, 'normal', False)
    by_muscle = measure.tracking_volume_contribution(snapshot, 'normal', False, FIXTURE['main'], FIXTURE['secondary'])
    assert {k:v.effective for k,v in by_muscle.items()} == case['expected']

@pytest.mark.parametrize('change', [{'set_type':'warmup'}, {'set_type':'drop'}, {'anomalous':True}, {'state':'pending'}, {'state':'skipped'}, {'parent_set_id':9}])
def test_incomplete_and_drop_are_not_working_roots(change):
    change=dict(change)
    case=deepcopy(FIXTURE['cases'][0]); state=change.pop('state',None)
    if state: case['snapshot']['result']={'state':state}
    case.update(change)
    assert measure.tracking_volume_contribution(TrackingSetSnapshot.model_validate(case['snapshot']),case['set_type'],case['anomalous'],FIXTURE['main'],FIXTURE['secondary'],parent_set_id=case['parent_set_id']) == {}

def test_canonical_state_overrides_stale_projection_and_legacy_is_preserved():
    snapshot=FIXTURE['cases'][0]['snapshot']
    row=SimpleNamespace(performance_snapshot=snapshot,set_type='normal',is_anomalous=False,parent_set_id=None,is_completed=False)
    assert measure.is_working_row(row)
    row.performance_snapshot=None
    assert not measure.is_working_row(row)
    row.is_completed=True
    assert measure.is_working_row(row)
    row.set_type='drop'
    assert not measure.is_working_row(row)
    assert measure.is_volume_row(row)


@pytest.mark.parametrize('case', FIXTURE['cases'])
def test_actual_volume_repository_counts_canonical_state(case):
    import asyncio
    from datetime import date
    from api.services.volume.repository import performed_for, physical_set_totals
    fact=SimpleNamespace(performance_snapshot=case['snapshot'], set_type='normal', is_completed=False,is_anomalous=False,parent_set_id=None)
    class Result:
        def __init__(self, rows): self.rows=rows
        def all(self): return self.rows
        def scalars(self): return self
    class DB:
        async def execute(self, statement):
            sql=str(statement)
            assert 'workout_session_sets.is_completed IS true' not in sql
            if 'user_calendar_days' in sql: return Result([])
            return Result([(FIXTURE['main'],FIXTURE['secondary'],fact)])
    window=SimpleNamespace(start_date=date(2026,10,1),end_date=date(2026,10,31))
    result=asyncio.run(performed_for(DB(),1,window))
    assert {k:v.effective for k,v in result.items()} == case['expected']


def test_analytics_volume_uses_canonical_state_and_separate_drop_channel():
    from datetime import datetime, timezone
    from api.services.analytics.types import RawSetFact
    from api.services.analytics.load import normalize_set
    from api.services.analytics.volume import volume_summary
    row=RawSetFact(workout_id=1,exercise_id=1,exercise_instance_id=1,set_id=1,set_number=1,exercise_order=1,
        started_at=datetime.now(timezone.utc),finished_at=datetime.now(timezone.utc),gym_id=None,gym_label=None,setup_id=None,
        set_type='normal',is_completed=False,is_anomalous=False,weight_kg=500,reps=100,effort_level='medium',
        load_context={'schema_version':1,'model':'barbell','input_basis':'full'},session_context=None,is_deload=None,performance_snapshot=FIXTURE['cases'][3]['snapshot'])
    result=volume_summary([normalize_set(row)],{1:{'main_muscle_group':FIXTURE['main'],'secondary_muscle_groups':FIXTURE['secondary']}},calendar_days=7)
    assert result['work_sets']==1
    assert result['muscles']['forearms']['normal']['effective']==.5
    assert result['tonnage'].value is None


def test_canonical_drop_keeps_separate_tonnage_but_never_becomes_working_root():
    from datetime import datetime, timezone
    from api.services.analytics.types import RawSetFact
    from api.services.analytics.load import normalize_set
    from api.services.analytics.volume import volume_summary
    row=RawSetFact(workout_id=1,exercise_id=1,exercise_instance_id=1,set_id=1,set_number=1,exercise_order=1,
        started_at=datetime.now(timezone.utc),finished_at=datetime.now(timezone.utc),gym_id=None,gym_label=None,setup_id=None,
        set_type='drop',is_completed=False,is_anomalous=False,weight_kg=10,reps=8,effort_level='medium',
        load_context={'schema_version':1,'model':'barbell','input_basis':'full'},session_context=None,is_deload=None,performance_snapshot=FIXTURE['cases'][0]['snapshot'],parent_set_id=99)
    result=volume_summary([normalize_set(row)],{},calendar_days=7)
    assert result['work_sets']==0
    assert result['drop_sets']==1
    assert result['drop']['tonnage'].value==80
    assert not measure.is_working_row(row)


def test_physical_totals_use_same_admission_without_stale_projection_gate():
    import asyncio
    from datetime import date
    from api.services.volume.repository import physical_set_totals
    performed=SimpleNamespace(performance_snapshot=FIXTURE['cases'][1]['snapshot'],set_type='normal',is_completed=False,is_anomalous=False,parent_set_id=None)
    pending=deepcopy(performed);pending.performance_snapshot=deepcopy(performed.performance_snapshot)
    pending.performance_snapshot['result']={'state':'pending'};pending.is_completed=True
    class Result:
        def __init__(self, rows): self.rows=rows
        def scalars(self): return self
        def all(self): return self.rows
    class DB:
        def __init__(self): self.calls=0
        async def execute(self, statement):
            self.calls+=1
            return Result([] if self.calls==1 else [performed,pending])
    window=SimpleNamespace(start_date=date(2026,10,1),end_date=date(2026,10,31))
    assert asyncio.run(physical_set_totals(DB(),1,window)) == (0,1)
