"""User-visible recovery with real history admission and read-only adapters."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from api.services.fatigue import service

NOW = datetime(2026, 11, 5, 0, tzinfo=timezone.utc)
RETURN = datetime(2026, 11, 3, 20, tzinfo=timezone.utc)
GOLDEN = json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())
LOAD_TRACKING_EVENTS = service.load_tracking_events

def row(at, canonical=False, **kw):
    values = dict(id=115,owner_id=1,started_at=at,import_source=None,analytics_snapshot=None,
        performance_snapshot=deepcopy(GOLDEN['fatigue'][0]['snapshot']) if canonical else None,
        performance_revision=1,analytics_load_snapshot=None,set_type='normal',parent_set_id=None,
        is_anomalous=False,is_completed=True,weight=100.,reps=10,effort_level='medium',
        main_muscle_group='chest',secondary_muscle_groups=['triceps'],fatigue_tier=2,
        exercise_id=1,exercise_source='default',set_uuid=None,set_id=1)
    values.update(kw)
    return SimpleNamespace(**values)

def history(canonical=False):
    return [row(RETURN-timedelta(days=d),canonical) for d in (60,57,54,51,48,45,42,39)]

async def report_for(monkeypatch, rows, now=NOW, **options):
    class DB:
        async def execute(self, stmt):
            assert 'workout_sessions.app_user_id' in str(stmt)
            return SimpleNamespace(all=lambda:rows)
    async def reference(*args): return None
    monkeypatch.setattr('api.services.fatigue.regional_repository.get_or_capture_reference',reference)
    loaded = await LOAD_TRACKING_EVENTS(DB(),1,now=now,model_version=service.TRACKING_MODEL_VERSION)
    async def legacy(*args): return service._Loaded()
    async def tracking(*args,**kw): return loaded
    monkeypatch.setattr(service,'_load',legacy)
    monkeypatch.setattr(service,'load_tracking_events',tracking)
    monkeypatch.setenv('P111_FATIGUE_MODE','active')
    return await service.compute_readiness(None,1,now,recovery_view=options.pop('recovery_view',True),**options)

async def test_mature_legacy_history_survives_return_after_39_days(monkeypatch):
    rows=history()+[row(RETURN) for _ in range(19)]
    saved=deepcopy(vars(rows[-1]))
    report=await report_for(monkeypatch,rows)
    assert report.systemic.z is not None
    assert report.recovery.state=='returning'
    assert report.recovery.source=='legacy'
    assert report.recovery.gap_days==39
    assert report.recovery.legacy_sets==19
    assert report.systemic.days_since_load==pytest.approx((NOW-RETURN).total_seconds()/86400)
    assert report.muscular['chest'].recovery_hours is not None
    assert report.confidence=='low'
    assert not report.can_postpone_deload
    assert vars(rows[-1])==saved

async def test_long_inactivity_keeps_history_and_residual_load_age(monkeypatch):
    report=await report_for(monkeypatch,history())
    assert report.recovery.state=='inactive'
    assert report.systemic.z is not None
    assert report.systemic.recovery_hours==0
    assert report.systemic.days_since_load>39
    assert report.muscular['chest'].days_since_load>39

async def test_canonical_return_uses_previous_baseline(monkeypatch):
    report=await report_for(monkeypatch,history(True)+[row(RETURN,True)])
    assert report.recovery.state=='returning'
    assert report.recovery.source=='canonical'
    assert report.systemic.z is not None
    assert report.confidence=='low'

async def test_mixed_records_supply_recovery_without_enabling_deload(monkeypatch):
    report=await report_for(monkeypatch,history()+[row(RETURN,True),row(RETURN)])
    assert report.systemic.z is not None
    assert report.recovery.source=='mixed'
    assert not report.can_postpone_deload
    assert report.tracking.mechanical.coverage.total==1

async def test_genuine_beginner_is_distinct_from_no_history(monkeypatch):
    report=await report_for(monkeypatch,[row(RETURN,True)])
    assert report.recovery.state=='building_history'
    assert report.systemic.z is None
    assert 0<report.recovery.remaining_days<14
    empty=await report_for(monkeypatch,[])
    assert empty.recovery.state=='no_history'

@pytest.mark.parametrize('reps',[None,-1,float('nan'),float('inf')])
async def test_unknown_or_invalid_legacy_quantity_does_not_become_zero(monkeypatch,reps):
    report=await report_for(monkeypatch,history()+[row(RETURN,reps=reps)])
    assert report.recovery.state=='limited_data'
    assert report.systemic.z is None
    assert 'unknown_dose' in report.recovery.reasons

async def test_missing_legacy_effort_is_disclosed(monkeypatch):
    report=await report_for(monkeypatch,history()+[row(RETURN,effort_level=None)])
    assert report.systemic.z is not None
    assert 'default_effort' in report.recovery.reasons
    assert report.confidence=='low'

async def test_nonworking_future_and_other_owner_rows_cannot_supply_history(monkeypatch):
    excluded=[row(RETURN-timedelta(days=60),**kw) for kw in
        [dict(owner_id=2),dict(set_type='warmup'),dict(parent_set_id=1),
         dict(is_anomalous=True),dict(is_completed=False)]]
    excluded.append(row(NOW+timedelta(days=1)))
    report=await report_for(monkeypatch,excluded+[row(RETURN)])
    assert report.recovery.state=='building_history'
    assert report.systemic.z is None

async def test_legacy_and_canonical_repetition_observations_have_same_au(monkeypatch):
    old=await report_for(monkeypatch,history()+[row(RETURN)])
    new=await report_for(monkeypatch,history(True)+[row(RETURN,True)])
    assert old.systemic.z is not None
    assert old.systemic.z==pytest.approx(new.systemic.z,abs=1e-10)
    assert old.muscular['chest'].z==pytest.approx(new.muscular['chest'].z,abs=1e-10)

async def test_zero_dose_stays_known_but_cannot_define_a_positive_return_baseline(monkeypatch):
    prior=history()
    for r in prior: r.reps=0
    report=await report_for(monkeypatch,prior+[row(RETURN)])
    assert report.systemic.z is None
    assert report.recovery.state=='limited_data'
    assert 'unusable_baseline' in report.recovery.reasons

async def test_automation_retains_canonical_inputs_when_view_includes_legacy(monkeypatch):
    report=await report_for(monkeypatch,history()+[row(RETURN)],recovery_view=False)
    assert report.systemic.z is None
    assert report.progression.chronic_level==0
    assert report.recovery is None

async def test_second_inactivity_reports_age_of_last_workout_not_old_break(monkeypatch):
    report=await report_for(monkeypatch,history()+[row(RETURN)],now=RETURN+timedelta(days=90))
    assert report.recovery.state=='inactive'
    assert report.recovery.gap_days==90
    assert report.systemic.z is not None

async def test_return_state_covers_all_first_14_calendar_days(monkeypatch):
    report=await report_for(monkeypatch,history()+[row(RETURN)],now=RETURN+timedelta(days=13))
    assert report.recovery.state=='returning'
    later=await report_for(monkeypatch,history()+[row(RETURN)],now=RETURN+timedelta(days=14))
    assert later.recovery.state=='ready'
