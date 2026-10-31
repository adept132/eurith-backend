import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta
import pytest
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.schemas.analytics_context import BodyMassSnapshot
from api.services.fatigue import tracking
from api.services.fatigue.params import DEFAULT_PARAMS as P

G=json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())
MUSCLES={'chest':1.,'triceps':.5,'front_delts':.5}

def snap(): return deepcopy(G['fatigue'][0]['snapshot'])
def impulse(s=None, mass=None, context=None): return tracking.tracking_impulse(TrackingSetSnapshot.model_validate(s or snap()),mass,2,MUSCLES,P, load_context=context)

@pytest.mark.parametrize('case',G['fatigue'],ids=lambda c:c['name'])
def test_au_without_fake_weight(case):
 i=tracking.tracking_impulse(TrackingSetSnapshot.model_validate(case['snapshot']),None,case['tier'],MUSCLES,P)
 if 'total_au' in case: assert i.systemic_au+sum(i.muscle_au.values()) == pytest.approx(case['total_au'],abs=1e-6)
 else:
  assert i.systemic_au == pytest.approx(case['systemic_au'],abs=1e-6)
  assert i.muscle_au == pytest.approx(case['muscle_au'],abs=1e-6)
  assert i.mechanical.value == pytest.approx(case['mechanical_value'],abs=1e-6)

@pytest.mark.parametrize('tier,share',[(1,.6),(2,.45),(3,.3)])
def test_tier_and_normalized_muscles(tier,share):
 i=tracking.tracking_impulse(TrackingSetSnapshot.model_validate(snap()),None,tier,MUSCLES,P)
 assert i.systemic_au == pytest.approx(10.12394105682*share,abs=1e-6)
 assert sum(i.muscle_au.values()) == pytest.approx(10.12394105682*(1-share),abs=1e-6)
 assert impulse().systemic_au == pytest.approx(4.555774,abs=1e-6)

@pytest.mark.parametrize('kind',['band','seconds','steps','unknown_mass','high_reps','unknown_reps','unknown_load','plates'])
def test_mechanical_unavailable_is_not_zero(kind):
 s=snap()
 if kind=='band':
  s['profile'].update(load_family='band_resistance',allowed_modes=['band_resistance'],weight_basis='none')
  s['result']['load']=dict(mode='band_resistance',band=dict(set_id='00000000-0000-4000-8000-000000000001',band_id='00000000-0000-4000-8000-000000000002',order_revision=1,position=0,label='100kg',nominal_max_kg=100))
 elif kind in {'seconds','steps'}:
  s=deepcopy(G['fatigue'][2 if kind=='seconds' else 3]['snapshot'])
 elif kind=='unknown_mass':
  s['profile'].update(load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='body_components');s['result']['load']={'mode':'bodyweight'};s['equipment_context']['physical_key']='pullup_bar:body_components'
 elif kind=='high_reps': s['result']['actual_reps']=61
 elif kind=='unknown_reps': s['result']['actual_reps']=None
 elif kind=='unknown_load': s['result']['load']=None
 elif kind=='plates': s['profile']['weight_basis']='plates_only';s['result']['load']['weight_kg']=0
 i=impulse(s)
 assert i.mechanical.value is None
 assert i.mechanical.status=='unavailable'
 assert i.mechanical.coverage.eligible==0 and i.mechanical.coverage.total==1
 assert i.mechanical.reason_codes

@pytest.mark.parametrize('mode,extra,weight',[('bodyweight',{},80),('added_weight',{'weight_kg':10},90),('assistance_kg',{'assistance_kg':30},50)])
def test_fullbody_saved_mass_and_allowlist(mode,extra,weight):
 s=snap();s['profile'].update(load_family='bodyweight',allowed_modes=[mode],weight_basis='body_components');s['result']['load']=dict(mode=mode,**extra)
 s['equipment_context']['physical_key']='pullup_bar:body_components'
 mass=BodyMassSnapshot(weight_kg=80,measured_on='2026-10-01',source='manual',captured_at='2026-10-01T00:00:00Z')
 assert impulse(s,mass,dict(schema_version=1,model="bodyweight",input_basis="body_components")).mechanical.value==pytest.approx(weight*10/(1+10/30)**1.5)
 s['equipment_context']['physical_key']='pushup:body_components'
 assert impulse(s,mass).mechanical.value is None

@pytest.mark.parametrize('state',['pending','skipped'])
def test_not_performed_has_no_history(state):
 s=snap();s['result']={'state':state}
 i=impulse(s)
 assert i.systemic_au is None and i.mechanical.status=='no_history'

def test_unknown_reps_and_zero_reps_remain_distinct():
 s=snap();s['result']['actual_reps']=None
 assert impulse(s).systemic_au is None
 s['result']['actual_reps']=0
 assert impulse(s).systemic_au==0
 assert impulse(s).mechanical.value==0

def test_mechanical_coverage_counts_observations():
 known=impulse().mechanical
 unknown=impulse(G['fatigue'][2]['snapshot']).mechanical
 assert tracking.aggregate_mechanical([]).status=='no_history'
 all_unknown=tracking.aggregate_mechanical([unknown,unknown])
 assert all_unknown.status=='unavailable' and all_unknown.value is None
 partial=tracking.aggregate_mechanical([known,unknown])
 assert partial.status=='partial' and partial.value==known.value
 assert partial.coverage.eligible==1 and partial.coverage.total==2
 assert tracking.aggregate_mechanical([known,known]).status=='complete'

async def test_loader_filters_roots_and_dates_and_reads_saved_mass_only():
 from api.services.fatigue.service import load_tracking_impulses
 now=datetime(2026,10,31,tzinfo=timezone.utc)
 def row(**changes):
  d=dict(id=1,started_at=now,import_source=None,performance_snapshot=snap(),analytics_snapshot=None,analytics_load_snapshot=None,performance_revision=3,set_type='normal',parent_set_id=None,is_anomalous=False,is_completed=False,main_muscle_group='chest',secondary_muscle_groups=['chest','triceps','triceps'],fatigue_tier=2)
  d.update(changes);return SimpleNamespace(**d)
 rows=[row(),row(set_type='warmup'),row(set_type='drop'),row(parent_set_id=1),row(is_anomalous=True),row(started_at=now+timedelta(days=1)),row(started_at=now-timedelta(days=50)),row(performance_snapshot=None)]
 for state in ['pending','skipped']:
  s=snap();s['result']={'state':state};rows.append(row(performance_snapshot=s,is_completed=True))
 class DB:
  async def execute(self,stmt):
   sql=str(stmt)
   assert 'workout_sessions.app_user_id' in sql
   assert 'workout_sessions.started_at <=' in sql
   assert 'is_completed IS true' not in sql
   return SimpleNamespace(all=lambda:rows)
 loaded=await load_tracking_impulses(DB(),1,now,P)
 assert len(loaded.impulses)==1
 assert loaded.total==1
 assert loaded.impulses[0].impulse.systemic_au==pytest.approx(4.555774,abs=1e-6)
 assert len(loaded.impulses[0].impulse.muscle_au)==2
 assert loaded.model_version=='p1-11-fatigue-v1'
 assert loaded.impulses[0].source_revision==3

def test_band_without_physical_weight_still_has_full_au():
 s=snap();s['profile'].update(load_family='band_resistance',allowed_modes=['band_resistance'],weight_basis='none')
 s['result']['load']=dict(mode='band_resistance',band=dict(set_id='00000000-0000-4000-8000-000000000001',band_id='00000000-0000-4000-8000-000000000002',order_revision=1,position=0,label='Light'))
 assert impulse(s).systemic_au==pytest.approx(4.555774,abs=1e-6)
 s['result']['load']['band']['nominal_max_kg']=500
 assert impulse(s).systemic_au==pytest.approx(4.555774,abs=1e-6)
 assert impulse(s).mechanical.value is None

async def test_loader_preserves_unknown_mass_and_never_uses_scalar_projection():
 from api.services.fatigue.service import load_tracking_impulses
 now=datetime(2026,10,31,tzinfo=timezone.utc)
 s=snap();s['profile'].update(load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='body_components')
 s['result']['load']={'mode':'bodyweight'};s['equipment_context']['physical_key']='pullup_bar:body_components'
 mass=dict(schema_version=1,weight_kg=80,measured_on='2026-10-01',source='manual',captured_at='2026-10-01T00:00:00Z')
 def row(analytics): return SimpleNamespace(id=1,started_at=now,import_source=None,performance_snapshot=s,analytics_snapshot=analytics,analytics_load_snapshot={'schema_version':1,'model':'bodyweight','input_basis':'body_components'},performance_revision=4,set_type='normal',parent_set_id=None,is_anomalous=False,is_completed=False,main_muscle_group='chest',secondary_muscle_groups=[],fatigue_tier=2,weight=9999,reps=9999)
 class DB:
  calls=0
  async def execute(self,stmt):
   self.calls+=1
   assert self.calls==1  # no journal/catalog fallback query
   return SimpleNamespace(all=lambda:[row(None),row({'body_mass':None}),row({'body_mass':mass})])
 loaded=await load_tracking_impulses(DB(),1,now,P)
 assert loaded.total==3
 assert [x.impulse.mechanical.value for x in loaded.impulses[:2]]==[None,None]
 assert loaded.impulses[-1].impulse.mechanical.value==pytest.approx(80*10/(1+10/30)**1.5)
 assert all(x.impulse.systemic_au==pytest.approx(4.555774,abs=1e-6) for x in loaded.impulses)


@pytest.mark.parametrize('context',[None,{'schema_version':1,'model':'partial_bodyweight','input_basis':'body_components'},{'schema_version':1,'model':'barbell','input_basis':'full'},{'schema_version':1,'model':'unknown','input_basis':'body_components'}])
def test_fullbody_requires_explicit_saved_supported_model(context):
 s=snap();s['profile'].update(load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='body_components');s['result']['load']={'mode':'bodyweight'}
 mass=BodyMassSnapshot(weight_kg=80,measured_on='2026-10-01',source='manual',captured_at='2026-10-01T00:00:00Z')
 assert impulse(s,mass,context).mechanical.value is None

async def test_existing_capture_writer_rejects_future_mass_before_persisting():
 from fastapi import HTTPException
 from api.services.analytics.snapshots import capture_workout_snapshot
 mass=BodyMassSnapshot(weight_kg=80,measured_on='2026-11-01',source='manual',captured_at='2026-10-31T00:00:00Z')
 workout=SimpleNamespace(analytics_snapshot=None,app_user_id=1,started_at=datetime(2026,10,31,tzinfo=timezone.utc))
 class DB:
  async def scalar(self,stmt): return 'UTC'
 with pytest.raises(HTTPException) as caught:
  await capture_workout_snapshot(DB(),workout,explicit_mass=mass)
 assert caught.value.status_code==422
 assert workout.analytics_snapshot is None
