import json
from copy import deepcopy
from pathlib import Path
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest
from api.services.fatigue.service import load_tracking_events, summarize_tracking_events, fatigue_mode
from api.schemas.exercise_tracking import P111_FATIGUE_MODEL_VERSION as VERSION

NOW=datetime(2026,10,31,tzinfo=timezone.utc)
G=json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())
def snapshot(): return deepcopy(G['fatigue'][0]['snapshot'])
def row(**kw):
    values=dict(id=1,owner_id=1,started_at=NOW,import_source=None,analytics_snapshot=None,
        performance_snapshot=snapshot(),performance_revision=3,analytics_load_snapshot=None,
        set_type='normal',parent_set_id=None,is_anomalous=False,is_completed=False,
        main_muscle_group='chest',secondary_muscle_groups=['triceps'],fatigue_tier=2,
        exercise_id=1,exercise_source='default',set_uuid='00000000-0000-4000-8000-000000000001')
    values.update(kw);return SimpleNamespace(**values)
class DB:
    def __init__(self,rows):self.rows=rows
    async def execute(self,stmt):
        sql=str(stmt)
        if 'workout_sessions' in sql:
            assert 'workout_sessions.app_user_id' in sql
            assert 'workout_sessions.started_at <=' in sql
        return SimpleNamespace(all=lambda:self.rows,scalar_one_or_none=lambda:None)
async def load(rows):return await load_tracking_events(DB(rows),1,now=NOW,model_version=VERSION)

async def test_future_events_are_excluded():
    events=await load([row(),row(started_at=NOW+timedelta(seconds=1)),row(owner_id=2)])
    summary=summarize_tracking_events(events,now=NOW)
    assert len(events.events)==1
    assert summary.quality['total']==1
    assert summary.systemic==pytest.approx(4.555774,abs=1e-6)
    assert summary.mechanical.coverage.total==1

async def test_scale_transition_blocks_unsupported_advice():
    summary=summarize_tracking_events(await load([row()]),now=NOW)
    assert not summary.comparability.can_postpone_deload
    assert 'insufficient_history' in summary.comparability.reason_codes
    from api.services.readiness.verdict import comparable_fatigue_periods
    assert not comparable_fatigue_periods(summary,None,owner_id=1)
    assert not comparable_fatigue_periods(summary,{'model_version':'legacy','owner_id':1},owner_id=1)

async def test_band_and_missing_data_stay_in_history():
    s=snapshot();s['profile'].update(load_family='band_resistance',allowed_modes=['band_resistance'],weight_basis='none')
    s['result']['load']=dict(mode='band_resistance',band=dict(set_id='00000000-0000-4000-8000-000000000003',band_id='00000000-0000-4000-8000-000000000004',order_revision=1,position=0,label='A'))
    s['profile']['regional_profile']=dict(known=True,regions={'shoulder':1},source='verified',revision=1)
    t=deepcopy(s);t['result']['load']['band']['band_id']='00000000-0000-4000-8000-000000000005'
    t['result']['actual_reps']=None;t['result']['goal_met']=False
    events=await load([row(performance_snapshot=s),row(performance_snapshot=t)])
    mixed_summary=summarize_tracking_events(events,now=NOW)
    assert len(events.events)==2
    assert mixed_summary.mechanical.status=='unavailable'
    assert mixed_summary.systemic is None
    assert mixed_summary.regions[0].value_cu is None
    assert not mixed_summary.comparability.can_postpone_deload
    assert 'changed_context' in mixed_summary.comparability.reason_codes

async def test_pending_skipped_anomalies_children_are_absent():
    rows=[row(set_type='warmup'),row(parent_set_id=1),row(is_anomalous=True)]
    for state in ['pending','skipped']:
        s=snapshot();s['result']={'state':state};rows.append(row(performance_snapshot=s))
    assert not (await load(rows)).events

async def test_channel_tau_and_unknown_profiles():
    summary=summarize_tracking_events(await load([row(started_at=NOW-timedelta(hours=36))]),now=NOW)
    import math
    assert summary.systemic==pytest.approx(4.555773598/math.e,abs=1e-6)
    assert summary.regions and all(not x.profile_known for x in summary.regions)
    assert summary.comparability.channels['C']=='unavailable'

@pytest.mark.parametrize('mode',['legacy','shadow','active'])
def test_explicit_mode(monkeypatch,mode):
    monkeypatch.setenv('P111_FATIGUE_MODE',mode);assert fatigue_mode()==mode

def test_default_and_invalid_mode(monkeypatch):
    monkeypatch.delenv('P111_FATIGUE_MODE',raising=False);assert fatigue_mode()=='legacy'
    monkeypatch.setenv('P111_FATIGUE_MODE','typo')
    with pytest.raises(ValueError):fatigue_mode()

async def test_shadow_does_not_claim_recovery_for_unmeasurable_work(monkeypatch):
    async def ref(*args):return None
    monkeypatch.setattr("api.services.fatigue.regional_repository.get_or_capture_reference",ref)
    from api.services.fatigue import service
    from api.services.fatigue.core import SetImpulse
    loaded=await load([row()])
    s=snapshot();s['profile'].update(metric='seconds');s['result'].pop('actual_reps',None);s['target']=None;s['result']['actual_seconds']=30.
    # Use the existing golden timed contract, which already has a valid target.
    timed=deepcopy(next(c['snapshot'] for c in G['fatigue'] if c['snapshot']['profile']['metric']=='seconds'))
    loaded=await load([row(performance_snapshot=timed)])
    async def old(*args):return service._Loaded(impulses=[SetImpulse(NOW-timedelta(days=20),100,10,2,'chest',(),2)],total=1,total_sessions=1,labeled=1)
    async def new(*args,**kw):return loaded
    monkeypatch.setattr(service,'_load',old);monkeypatch.setattr(service,'load_tracking_events',new)
    monkeypatch.setenv('P111_FATIGUE_MODE','shadow')
    report=await service.compute_readiness(None,1,NOW)
    assert report.systemic.band=='unknown'
    assert not report.can_postpone_deload
    assert report.tracking is not None

def test_periodization_incomplete_guard_blocks_postponement():
    from api.services.periodization.types import FatigueSignal,DecisionInput,BlockPosition
    from api.services.periodization.decide import decide
    inp=DecisionInput(position=BlockPosition(2,'medium',2,4,10,1,False,False),
        fatigue=FatigueSignal(chronic_level=10,chronic_at_block_start=100,can_postpone_deload=False),workouts_to_planned_deload=1)
    assert not decide(inp)

async def test_verified_saved_sled_prior_without_current_catalog(monkeypatch):
    from api.services.fatigue.regional_repository import sled_catalog_reference
    s=deepcopy(next(c['snapshot'] for c in G['regional'] if c['snapshot']['profile']['weight_basis']=='plates_only'))
    s['profile'].update(source='p111_verified_catalog',revision=1,pattern_variant='sled_push',equipment_requirements=['sled'])
    s['result']['load']['weight_kg']=0
    s['profile']['regional_profile']=dict(known=True,regions={'knee':1},source='verified',revision=1)
    a=await load([row(performance_snapshot=s)])
    assert a.events[0].regions[5].value_cu==pytest.approx(.5)
    import api.services.exercise_catalog_tracking as catalog
    monkeypatch.setattr(catalog,'load_tracking_catalog',lambda:[])
    b=await load([row(performance_snapshot=s)])
    assert b.events[0].regions==a.events[0].regions
    for change in [{'source':'custom'},{'revision':2},{'pattern_variant':'other'}]:
        bad=deepcopy(s);bad['profile'].update(change)
        c=await load([row(performance_snapshot=bad)])
        assert c.events[0].regions[5].value_cu is None

async def test_comparable_periods_require_full_owner_model_and_context_identity():
    from api.services.readiness.verdict import comparable_fatigue_periods
    summary=summarize_tracking_events(await load([row(started_at=NOW-timedelta(days=20)),row()]),now=NOW)
    assert summary.comparability.can_postpone_deload
    assert comparable_fatigue_periods(summary,deepcopy(summary.comparison_identity),owner_id=1)
    for field,value in [('owner_id',2),('model_version','old'),('scopes',[]),('channels',{'A':'partial','B':'complete'})]:
        baseline=deepcopy(summary.comparison_identity);baseline[field]=value
        assert not comparable_fatigue_periods(summary,baseline,owner_id=1)

async def test_active_uses_only_new_au_with_muscle_specific_history(monkeypatch):
    from api.services.fatigue import service
    s=snapshot()
    loaded=await load([row(started_at=NOW-timedelta(days=20)),row()])
    async def old(*args):return service._Loaded()
    async def new(*args,**kw):return loaded
    monkeypatch.setattr(service,'_load',old);monkeypatch.setattr(service,'load_tracking_events',new)
    monkeypatch.setenv('P111_FATIGUE_MODE','active')
    report=await service.compute_readiness(None,1,NOW)
    assert report.model_version==VERSION
    assert report.systemic.z is not None
    assert report.tracking.mechanical.status=='complete'
    assert report.mechanical.band=='unknown'
    # The active progression is AU, whereas the old empty mechanical series is 0.
    assert report.progression.chronic_level>0
    assert set(report.muscular)=={'chest','triceps'}

@pytest.mark.parametrize('mode',['legacy','shadow'])
@pytest.mark.parametrize('load_mode',['bodyweight','assistance_kg','added_weight','external_weight'])
async def test_legacy_coverage_is_distinct_from_new_b(monkeypatch,mode,load_mode):
    from api.services.fatigue import service
    from api.services.fatigue.core import SetImpulse
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    from api.services.exercise_tracking.writes import apply_tracking_update
    case=deepcopy(G['regional'][-1])
    s=case['snapshot'] if load_mode!='external_weight' else snapshot()
    if load_mode!='external_weight':
        s['profile']['allowed_modes']=['bodyweight','added_weight','assistance_kg']
        s['result']['load']=({'mode':'assistance_kg','assistance_kg':30} if load_mode=='assistance_kg'
            else {'mode':'added_weight','weight_kg':0} if load_mode=='added_weight' else {'mode':'bodyweight'})
        # Assignment is immaterial to recovery; avoid pairing another load's goal.
        s['target']=None
    record=row(performance_snapshot=None,performance_revision=0,
        analytics_snapshot={'body_mass':case['body_mass']},analytics_load_snapshot=case['load_context'])
    apply_tracking_update(record,TrackingSetSnapshot.model_validate(s),0)
    async def ref(*args):return None
    monkeypatch.setattr('api.services.fatigue.regional_repository.get_or_capture_reference',ref)
    loaded=await load([record])
    assert loaded.events[0].impulse.mechanical.status=='complete'
    async def old(*args):return service._Loaded(impulses=[SetImpulse(NOW-timedelta(days=20),100,10,2,'chest',(),2)],total=1,total_sessions=1,labeled=1)
    async def new(*args,**kw):return loaded
    monkeypatch.setattr(service,'_load',old);monkeypatch.setattr(service,'load_tracking_events',new)
    monkeypatch.setenv('P111_FATIGUE_MODE',mode)
    report=await service.compute_readiness(None,1,NOW)
    if load_mode=='external_weight':
        assert report.systemic.band!='unknown'
        assert report.systemic.recovery_hours==0.
    else:
        assert report.systemic.band=='unknown'
        assert report.systemic.recovery_hours is None
        assert report.mechanical.recovery_hours is None
        assert all(m.recovery_hours is None for m in report.muscular.values())
