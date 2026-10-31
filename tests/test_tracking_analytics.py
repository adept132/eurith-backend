from dataclasses import replace
from datetime import date, timedelta
import pytest
from tests.test_tracking_records import NOW, snapshot, row
from api.services.analytics.load import lombardi, normalize_set
from api.services.analytics.tracking import tracking_series
from api.services.analytics.types import AnalyticsFacts, AnalyticsQuery, ResolvedPeriod
from api.services.analytics.service import _exercise

def test_p108_scope_and_formula_are_preserved():
    assert lombardi(100,8)==pytest.approx(123.1144413345)
    assert lombardi(100,100) is not None
    from api.services.analytics.strength import record_history
    a=normalize_set(row(snapshot(8,100,metric='reps'),id=1,days=2,is_completed=True,weight_kg=100,reps=8,setup_id='a'))
    b=normalize_set(row(snapshot(8,90,metric='reps'),id=2,is_completed=True,weight_kg=90,reps=8,setup_id='b'))
    records=record_history([a,b])
    assert records['best']['e1rm']==pytest.approx(123.1144413345)
    assert records['events']==[]

def test_service_adds_native_series_and_full_history_frontier():
    old=normalize_set(row(snapshot(50,24,metric='steps'),id=1,days=400))
    new=normalize_set(row(snapshot(45,20,metric='steps'),id=2))
    period=ResolvedPeriod(date(2026,10,1),date(2026,10,31),'UTC',NOW-timedelta(days=30),NOW+timedelta(days=1),None)
    facts=AnalyticsFacts(period,[new],[],[old,new],[],[],[],7,as_of=NOW,graph_sets=[old,new])
    result=_exercise(facts,AnalyticsQuery(),101)
    assert result.rules_version=='p1-08-v1'
    assert result.tracking_series[0].tracking_rules_version=='p1-11-records-v1'
    assert result.tracking_series[0].points[0].dose.value==45
    assert result.tracking_series[0].record_events==[]
    assert result.tracking_series[0].record_frontier[0].dose.value==50
    assert result.summary.best_e1rm.value is None
    assert result.summary.volume.tonnage.value is None

def test_native_coverage_keeps_unknown_and_rejects_pending_and_future():
    unknown=snapshot();unknown['result'].update(actual_seconds=None,goal_met=False)
    pending=snapshot();pending['result']={'state':'pending'}
    rows=[row(id=1),row(unknown,id=2),row(pending,id=3),row(id=4,days=-1)]
    series=tracking_series(rows, rows, as_of=NOW)[0]
    assert series.coverage.used==1 and series.coverage.total==2
    assert 'unknown_dose' in series.reasons
    assert len(series.points)==2

def test_historical_correction_recomputes_frontier_without_cached_events():
    old=row(snapshot(50,24,metric='steps'),id=1,days=400)
    new=row(snapshot(45,20,metric='steps'),id=2)
    assert tracking_series([new],[old,new],as_of=NOW)[0].record_events==[]
    old=replace(old,performance_snapshot=snapshot(40,20,metric='steps'))
    result=tracking_series([new],[old,new],as_of=NOW)[0]
    assert len(result.record_events)==1 and result.record_events[0].dose.value==45

def test_preview_baseline_and_compact_preserve_native_provenance():
    from api.services.analytics.compact import pack_resource
    old=normalize_set(row(id=1,days=3));new=normalize_set(row(snapshot(40),id=2))
    period=ResolvedPeriod(date(2026,10,1),date(2026,10,31),'UTC',NOW-timedelta(days=30),NOW+timedelta(days=1),None)
    facts=AnalyticsFacts(period,[new],[],[old],[],[],[],7,as_of=NOW,
        preview_start=NOW-timedelta(days=2),graph_sets=[old,new])
    result=_exercise(facts,AnalyticsQuery(preview_workout_id=99),101)
    native=result.tracking_series[0]
    assert native.record_frontier[0].dose.value==30
    assert native.record_events[0].dose.value==40
    compact=pack_resource(result,'exercise','owner')
    assert compact.model_dump(mode='json')['payload']['tracking_series']==result.model_dump(mode='json')['tracking_series']

def test_unknown_native_load_does_not_inherit_numeric_projection():
    snap=snapshot(8,metric='reps');snap['result']['load']=None
    normalized=normalize_set(row(snap,is_completed=True))
    assert normalized.e1rm_weight_kg is None and normalized.tonnage_kg is None

@pytest.mark.parametrize('preview',[False,True])
def test_empty_chart_period_keeps_full_history_frontier_and_preview_cutoff(preview):
    old=normalize_set(row(snapshot(50,24,metric='steps'),id=1,days=400))
    later=normalize_set(row(snapshot(60,24,metric='steps'),id=2,days=100))
    period=ResolvedPeriod(date(2026,10,1),date(2026,10,31),'UTC',NOW-timedelta(days=30),NOW+timedelta(days=1),None)
    facts=AnalyticsFacts(period,[],[],[old] if preview else [old,later],[],[],[],7,
        as_of=NOW,preview_start=NOW-timedelta(days=200) if preview else None,graph_sets=[old,later])
    result=_exercise(facts,AnalyticsQuery(preview_workout_id=99 if preview else None),101)
    assert len(result.tracking_series)==1
    series=result.tracking_series[0]
    assert series.metric=='steps'
    assert series.points==series.record_events==series.record_baselines==[]
    assert series.coverage.used==series.coverage.total==0
    assert series.record_frontier[0].dose.value==(50 if preview else 60)

def test_baseline_only_metric_keeps_empty_series():
    old=row(snapshot(50,metric='steps'),id=1,days=400)
    series=tracking_series([],[],as_of=NOW,record_rows=[old])
    assert len(series)==1 and series[0].metric=='steps'
    assert series[0].record_frontier[0].dose.value==50

def test_native_series_serializes_only_relevant_authoritative_band_order_proof():
    from tests.test_tracking_records import band
    from uuid import UUID
    orders={(UUID(int=1),1):(UUID(int=11),UUID(int=12)),(UUID(int=9),1):(UUID(int=99),)}
    old=row(snapshot(load=band(band_id=12,position=1)),id=1,days=3)
    new=row(snapshot(load=band()),id=2,days=1)
    native=tracking_series([new],[old,new],as_of=NOW,orders=orders)[0]
    wire=native.model_dump(mode='json')
    assert wire['band_orders']==[{'set_id':str(UUID(int=1)),'order_revision':1,'band_ids':[str(UUID(int=11)),str(UUID(int=12))]}]
    assert len(wire['record_history'])==2
    assert len(native.record_events)==1

def test_report_adapter_exports_native_events_from_same_analytics_without_fake_e1rm():
    from types import SimpleNamespace as N
    from api.services.reports.metrics import from_analytics
    from api.services.reports.service import build_payload
    from tests.test_tracking_records import point
    import json
    p=point(40,id=2)
    resource=N(scope=N(period=N(start=date(2026,10,1),end=date(2026,10,31)),timezone='UTC'),
        volume=N(muscles={},work_sets=2,tonnage=N(value=None)),
        adherence=N(planned_days=1,completed_days=1,missed_days=0,reason=None),
        effort=N(mean_rir=N(value=2,coverage=N(used=2,total=2))),intensity=N(value=None),sessions=1,total_minutes=20,
        exercises={101:N(points=[],record_events=[],tracking_series=[N(tracking_rules_version='p1-11-records-v1',record_events=[p])])})
    metrics=from_analytics(resource,'month',None,{101:'Hold'})
    assert len(metrics.records)==1
    record=metrics.records[0]
    assert record.record_type=='native_tracking' and record.value==40
    payload=build_payload(metrics,[],analytics_meta={'data_revision':7})
    native=payload['metrics']['records'][0]['tracking_record']
    assert native['set_uuid']==p.set_uuid and native['dose']['source']=='actual'
    assert native['context']['target']['value']==40
    json.dumps(payload)
