"""Task 13 query budgets and Task 22 real HTTP/DB lifecycle acceptance."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
from sqlalchemy import event, update
from app.database import engine
from api.services.models import (Exercise, WorkoutSession, WorkoutSessionExercise,
    WorkoutSessionSet, BandSet, BandSetOrderVersion, AnalyticsRecordProjection, AnalyticsState)
from api.services.analytics.repository import load_facts
from api.services.analytics.types import AnalyticsQuery
from api.services.analytics.state import mark_dirty
from api.services.analytics.rebuild import rebuild_user, active_records
from tests.test_tracking_records import snapshot

from copy import deepcopy
from sqlalchemy import select, func
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.services.exercise_tracking.dose import resolve_dose
from api.services.progression.metric_types import MetricContext
from api.services.progression.metric_engine import plan_metric_positions
from api.services.volume.measure import tracking_volume_contribution
from api.services.fatigue.tracking import tracking_impulse
from api.services.fatigue.regional import regional_impulse
from api.services.analytics.tracking import tracking_point
from api.services.analytics.tracking_records import tracking_record_frontier
from tests.test_tracking_records import row
from tests.test_metric_progression import GOLDEN
from tests.integration.test_machine_mode_sync import snapshot as sync_snapshot

SCENARIOS = [
    ('new_plank_without_history', 'success'),
    ('missed_hold', 'two_misses'),
    ('early_stop_late_stop', 'success'),
    ('carry', 'steps_40'),
    ('one_hand', 'success'),
    ('band_bodyweight_added_weight', 'weak_to_bw'),
    ('personal_set_elsewhere', 'personal_band_new_gym'),
    ('empty_sled', 'empty_sled'),
    ('metric_replacement', None),
    ('offline', 'success'),
    ('legacy_plank_reps', None),
    ('incomplete_mechanics', None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('name,golden_name', SCENARIOS, ids=[s[0] for s in SCENARIOS])
async def test_p111_twelve_scenarios(name, golden_name, client, db, fresh_exercise, test_user, monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'true')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'true')
    if name in {'metric_replacement','legacy_plank_reps','incomplete_mechanics'}:
        # The general no-history fixture uses the noncanonical word "back".
        # These real plank/crunch volume cases require their actual muscle key.
        fresh_exercise.main_muscle_group='abs'
        await db.commit()
    # These three scenarios require distinct persisted history/replacement seams.
    # A generic golden calculation cannot establish their defining behavior.
    if name == 'metric_replacement':
        await _assert_metric_replacement(client, db, fresh_exercise, test_user.id)
        return
    if name == 'legacy_plank_reps':
        await _assert_legacy_plank(client, db, fresh_exercise, test_user.id)
        return
    if name == 'incomplete_mechanics':
        monkeypatch.setenv('P111_FATIGUE_MODE', 'active')
        await _assert_incomplete_mechanics(client, db, fresh_exercise, test_user.id)
        return
    # Preserve a real scalar HTTP fact alongside each generic canonical case;
    # do not inject legacy fixture history into the independent readiness owner.
    seeded_history = fresh_exercise
    await _sync_finished(client,db,seeded_history.id,None,
        legacy_projection={'weight':40,'reps':12,'is_completed':True})
    exercise_id = (await db.scalar(select(WorkoutSessionExercise.exercise_id).join(
        WorkoutSession).where(WorkoutSession.app_user_id == test_user.id)))
    case = deepcopy(next(c for c in GOLDEN if c['name'] == golden_name))
    context = case['context']
    facts = context['history']
    if name in {'new_plank_without_history','missed_hold','early_stop_late_stop','legacy_plank_reps','offline'}:
        context['profile'].update(load_family='bodyweight',allowed_modes=['bodyweight'],weight_basis='none')
        context['equipment']['loads']=[{'mode':'bodyweight'}]
        for fact in facts:
            fact['snapshot']['profile']=deepcopy(context['profile'])
            fact['snapshot']['target']['load']={'mode':'bodyweight'}
            fact['snapshot']['result']['load']={'mode':'bodyweight'}
    if name in {'carry','one_hand'}:
        context=deepcopy(next(c['context'] for c in GOLDEN if c['name']=='steps_40'))
        facts=context['history']
        context['profile'].update(weight_basis='per_implement',implement_count=2 if name=='carry' else 1)
        context['equipment']['loads']=[{'mode':'external_weight','weight_kg':24},{'mode':'external_weight','weight_kg':28}]
        for fact in facts:
            fact['snapshot']['profile']=deepcopy(context['profile'])
            fact['snapshot']['target']['load']['weight_kg']=24
            fact['snapshot']['result']['load']['weight_kg']=24
        case['expected'].update(value=20,reason_code='load_up',misses=0)
    if name in {'band_bodyweight_added_weight','personal_set_elsewhere'}:
        context['profile']['metric']='reps'
        context['range']={'minimum':6,'maximum':12,'increment':1}
        for fact in facts:
            snap=fact['snapshot'];snap['profile']['metric']='reps'
            snap['target'].update(metric='reps',value=12)
            snap['result'].update(actual_reps=12,actual_seconds=None)
        case['expected']['value']=6
    if name=='empty_sled':
        context['profile'].update(metric='steps',weight_basis='plates_only')
        context['range']={'minimum':20,'maximum':40,'increment':5}
        for fact in facts:
            fact['snapshot']['profile']=deepcopy(context['profile'])
            fact['snapshot']['target']['metric']='steps'
    submitted = deepcopy(facts[-1]['snapshot'] if facts else snapshot())
    # Portable personal bands keep their identity; register the actual resource
    # through HTTP so sync ownership checks are exercised, never mocked away.
    bands = [f['snapshot']['target']['load']['band'] for f in facts
             if f['snapshot'].get('target') and f['snapshot']['target']['load'].get('band')]
    for band in {b['set_id']: b for b in bands}.values():
        order = next(o for o in context['orders'] if o['set_id'] == band['set_id'])
        response = await client.put('/bands/sets/' + band['set_id'], json={
            'id': band['set_id'], 'name': 'Acceptance personal set', 'ownership': 'personal',
            'expected_revision': 0, 'bands': [dict(id=bid, label='Acceptance band', position=i)
                for i, bid in enumerate(order['band_ids'])]})
        assert response.status_code == 200, response.text
    # Keep historical rows untouched while recording a canonical fact alongside.
    legacy_before = [(s.id, s.weight, s.reps, s.performance_snapshot) for s in
        (await db.scalars(select(WorkoutSessionSet))).all()]
    # Gym IDs in the golden are pure context identities. HTTP uses the portable
    # physical key with no fabricated foreign gym membership.
    submitted['equipment_context']['gym_profile_id'] = None
    submitted['equipment_context']['setup_id'] = None
    submitted = TrackingSetSnapshot.model_validate(submitted).model_dump(mode='json')
    uuid = str(uuid4())
    body = sync_snapshot(exercise_id, sets=[dict(client_uuid=uuid, set_number=1,
        performance_snapshot=submitted, expected_performance_revision=0)])
    response = await client.post('/sync/workouts', json=body)
    assert response.status_code == 200, response.text
    repeated = await client.post('/sync/workouts', json=body)
    assert repeated.status_code == 200, repeated.text
    db.expire_all()
    stored = await db.scalar(select(WorkoutSessionSet).where(WorkoutSessionSet.client_uuid == uuid))
    duplicate_count = await db.scalar(select(func.count()).select_from(WorkoutSessionSet).where(WorkoutSessionSet.client_uuid == uuid))
    assert stored.performance_snapshot == submitted and duplicate_count == 1
    for ident, weight, reps, old_snapshot in legacy_before:
        old = await db.get(WorkoutSessionSet, ident)
        assert (old.weight, old.reps, old.performance_snapshot) == (weight, reps, old_snapshot)
    canonical = TrackingSetSnapshot.model_validate(stored.performance_snapshot)
    dose = resolve_dose(canonical)
    volume = tracking_volume_contribution(canonical, 'normal', False, 'chest', ['triceps', 'triceps'])
    assert volume['chest'].effective == 1 and volume['triceps'].effective == .5
    impulse = tracking_impulse(canonical, None, 1, {'chest': 1, 'triceps': .5})
    assert impulse.quality.dose_source == dose.source
    assert impulse.mechanical.status == 'unavailable'
    assert impulse.mechanical.value is None
    regional = regional_impulse(canonical, None, None, None)
    assert regional and all(r.dose_source == dose.source for r in regional)
    assert all(not r.profile_known and r.value_cu is None for r in regional)
    if name=='empty_sled':
        from api.services.fatigue.regional import RegionalReference
        from api.schemas.exercise_tracking import RegionalProfile
        success=deepcopy(submitted)
        success['target']['value']=30
        success['result']['goal_met']=True
        success['profile']['regional_profile']={'known':True,'regions':{'shoulder':1},'source':'catalog','revision':1}
        success=TrackingSetSnapshot.model_validate(success)
        ref=RegionalReference(40,'catalog:p1-11-fatigue-v1:sled',datetime.now(timezone.utc),None,'p1-11-fatigue-v1',success.equipment_context.physical_key)
        shoulder=next(r for r in regional_impulse(success,None,ref,None) if r.region=='shoulder')
        assert shoulder.value_cu == .5
        assert canonical.result.load.weight_kg==0 and impulse.systemic_au>0
    if name=='carry':
        assert canonical.profile.implement_count==2 and canonical.result.load.weight_kg==24
        from api.services.fatigue.regional import reference_load_kg
        assert reference_load_kg(canonical,None)==48
        assert stored.reps is None  # steps never manufacture scalar tonnage/e1RM
    if name=='one_hand':
        assert canonical.profile.implement_count==1 and sum(v.direct for v in volume.values())==1
    point = tracking_point(row(stored.performance_snapshot))
    assert point.dose.source == dose.source
    frontier = tracking_record_frontier([point])
    assert bool(frontier) == (dose.value is not None)
    result = plan_metric_positions(MetricContext.model_validate(context)).sets[0]
    expected = case['expected']
    assert result.reason_code == expected['reason_code']
    assert (result.target.value if result.target else None) == expected['value']
    assert result.misses == expected['misses']
    if name in {'carry','one_hand'}:
        assert result.target.load.weight_kg==28
    if name=='early_stop_late_stop':
        assert canonical.result.actual_seconds is None and dose.value==30 and dose.source=='credited_target'
    if name=='new_plank_without_history':
        empty=deepcopy(context);empty['history']=[]
        first=plan_metric_positions(MetricContext.model_validate(empty)).sets[0]
        assert first.target is None and first.reason_code=='no_basis'


def _bodyweight_profile(metric='seconds'):
    return dict(schema_version=1, metric=metric, load_family='bodyweight',
        allowed_modes=['bodyweight'], weight_basis='none',
        execution_kind='static' if metric == 'seconds' else 'dynamic',
        regional_profile=dict(known=False, regions={}, source='test', revision=1),
        source='test', revision=1)


def _fact(profile, amount, physical='portable::none:1'):
    metric = profile['metric']
    return TrackingSetSnapshot.model_validate(dict(schema_version=1, profile=profile,
        equipment_context={'physical_key':physical},
        target=dict(assignment_id=str(uuid4()), metric=metric, value=amount,
            load={'mode':'bodyweight'}, target_rir=2),
        result=dict(state='performed', load={'mode':'bodyweight'}, goal_met=True,
            actual_reps=amount if metric == 'reps' else None,
            effort_level='medium', effort_source='mode_default'))).model_dump(mode='json')


async def _sync_finished(client, db, exercise_id, value, *, at=None, legacy_projection=None):
    """Real HTTP write/replay plus exact reloaded canonical fact and identity."""
    at = at or datetime.now(timezone.utc)-timedelta(hours=1)
    uid = str(uuid4())
    item = dict(client_uuid=uid,set_number=1,performance_snapshot=value,
        expected_performance_revision=0)
    if legacy_projection:
        item.update(legacy_projection)
    body = sync_snapshot(exercise_id, sets=[item])
    body.update(started_at=at.isoformat(), finished_at=(at+timedelta(minutes=20)).isoformat(), status='finished')
    first = await client.post('/sync/workouts', json=body)
    assert first.status_code == 200, first.text
    replay = await client.post('/sync/workouts', json=body)
    assert replay.status_code == 200, replay.text
    db.expire_all()
    stored = await db.scalar(select(WorkoutSessionSet).where(WorkoutSessionSet.client_uuid == uid))
    assert stored.performance_snapshot == value
    assert await db.scalar(select(func.count()).select_from(WorkoutSessionSet).where(
        WorkoutSessionSet.client_uuid == uid)) == 1
    return first.json()['workout']['id'], stored.id, uid


async def _assert_persisted_channels(db, owner, refs, expected_count, mechanical_status):
    """Volume/A/B/C/source checks consume real repository rows for these seams."""
    from api.services.fatigue.service import load_tracking_events,summarize_tracking_events
    from api.schemas.exercise_tracking import P111_FATIGUE_MODEL_VERSION
    now=datetime.now(timezone.utc)
    facts=await load_facts(db,owner,AnalyticsQuery(period='all'),exercise_ids=set(refs))
    native=[r for r in facts.graph_sets if r.performance_snapshot is not None]
    assert len(native)==expected_count
    direct=0
    for fact in native:
        exercise=await db.get(Exercise,fact.exercise_id)
        volume=tracking_volume_contribution(fact.performance_snapshot,fact.set_type,
            fact.is_anomalous,exercise.main_muscle_group,exercise.secondary_muscle_groups,
            parent_set_id=fact.parent_set_id)
        direct+=sum(v.direct for v in volume.values())
        point=tracking_point(fact)
        assert point.dose==resolve_dose(TrackingSetSnapshot.model_validate(fact.performance_snapshot))
    assert direct==expected_count
    loaded=await load_tracking_events(db,owner,now=now,model_version=P111_FATIGUE_MODEL_VERSION)
    summary=summarize_tracking_events(loaded,now=now)
    assert summary.quality['total']==expected_count
    assert summary.systemic>0 and summary.comparability.channels['A']=='complete'
    assert summary.mechanical.status==mechanical_status
    assert summary.comparability.channels['B']==mechanical_status
    assert summary.comparability.channels['C'] in {'unavailable','partial'}
    assert len(summary.quality['dose_sources'])==expected_count
    return native


async def _assert_metric_replacement(client, db, exercise, owner):
    profile = _bodyweight_profile()
    exercise.tracking_profile = profile
    other = Exercise(app_user_id=owner, source='custom', name='Acceptance crunch '+str(uuid4()),
        category='isolation', difficulty='beginner', main_muscle_group=exercise.main_muscle_group,
        equipment_needed=[], tracking_profile=_bodyweight_profile('reps'))
    db.add(other); await db.commit()
    source_id, other_id = exercise.id, other.id
    seconds = _fact(profile,30)
    old_workout, old_set, old_uuid = await _sync_finished(client,db,source_id,seconds)
    stale = deepcopy(seconds['target'])
    config = dict(range={'minimum':20,'maximum':60,'increment':5},
        equipment={'context':seconds['equipment_context'],'loads':[{'mode':'bodyweight'}]},
        retained_targets={'1':stale})
    async def replace_once():
        started = await client.post('/workouts/start',json={'source':'free'})
        assert started.status_code == 200, started.text
        wid = started.json()['id']
        added = await client.post(f'/workouts/{wid}/exercises',json={
            'exercise_id':source_id,'tracking_defaults':config})
        assert added.status_code == 200, added.text
        previous = added.json()['exercises'][0]
        response = await client.post(f"/exercises/sessions/{wid}/exercises/{previous['id']}/replace",
            json={'new_exercise_id':other_id})
        assert response.status_code == 200, response.text
        reread = await client.get(f'/workouts/{wid}')
        assert reread.status_code == 200, reread.text
        return wid, next(e for e in reread.json()['exercises'] if e['exercise']['id']==other_id)
    wid, new = await replace_once()
    assert new['prescription']['scheme'] == 'metric_position'
    assert new['prescription']['reason_code'] == 'no_basis'
    assert new['prescription']['range'] == {'minimum':6.,'maximum':12.,'increment':1.}
    assert all(s['target'] is None and s['misses']==0 for s in new['prescription']['sets'])
    assert new['tracking_defaults']['retained_targets'] == {}
    assert stale['assignment_id'] not in str(new['tracking_defaults'])
    # Choose the crunch's own first assignment. It must never inherit seconds30.
    reps = _fact(_bodyweight_profile('reps'),8)
    saved = await client.post(f"/workout-session-exercises/{new['id']}/sets",json={
        'performance_snapshot':reps,'expected_performance_revision':0})
    assert saved.status_code == 200, saved.text
    reps_uuid = saved.json()['client_uuid']
    assert (await client.post(f'/workouts/{wid}/finish')).status_code == 200
    _, with_basis = await replace_once()
    next_target = with_basis['prescription']['sets'][0]['target']
    assert next_target['metric']=='reps' and next_target['value']==9
    assert next_target['assignment_id'] != stale['assignment_id']
    # History is reloaded through actual HTTP and the analytics repository.
    history = await client.get(f'/exercises/{source_id}/history/{old_workout}')
    assert history.status_code == 200, history.text
    assert history.json()['sets'][0]['performance_snapshot'] == seconds
    db.expire_all()
    assert (await db.get(WorkoutSessionSet,old_set)).performance_snapshot == seconds
    from api.services.progression.metric_repository import load_metric_history_batch
    histories = await load_metric_history_batch(db,owner,[source_id,other_id])
    assert [f.snapshot.profile.metric for f in histories[source_id]] == ['seconds']
    assert [f.snapshot.result.actual_reps for f in histories[other_id]] == [8]
    await rebuild_user(db,owner)
    old_records = await active_records(db,owner,source_id,'all')
    new_records = await active_records(db,owner,other_id,'all')
    assert [(p['set_uuid'],p['dose']['value'],p['dose']['source']) for p in old_records['tracking']['frontier']] == [(old_uuid,30.,'credited_target')]
    assert [(p['set_uuid'],p['dose']['value']) for p in new_records['tracking']['frontier']] == [(reps_uuid,8.)]
    assert old_records['tracking']['events']==[] and new_records['tracking']['events']==[]
    await _assert_persisted_channels(db,owner,[source_id,other_id],2,'unavailable')


async def _assert_legacy_plank(client, db, exercise, owner):
    # Add a genuine deliberately extreme reps fact on this SAME exercise before
    # the canonical seconds fact. The current profile must never retrofit it.
    source_id = exercise.id
    legacy_workout = WorkoutSession(app_user_id=owner,source='free',status='finished',
        started_at=datetime.now(timezone.utc)-timedelta(days=1),
        finished_at=datetime.now(timezone.utc)-timedelta(hours=23))
    db.add(legacy_workout); await db.flush()
    instance = WorkoutSessionExercise(workout_session_id=legacy_workout.id,exercise_id=source_id,order_index=0)
    db.add(instance); await db.flush()
    legacy = WorkoutSessionSet(workout_session_exercise_id=instance.id,set_number=1,
        set_type='normal',is_completed=True,weight=99,reps=999,client_uuid=str(uuid4()))
    db.add(legacy); await db.flush()
    legacy_id = legacy.id
    before = [(r.id,r.weight,r.reps,r.performance_snapshot) for r in
        (await db.scalars(select(WorkoutSessionSet).join(WorkoutSessionExercise).where(
            WorkoutSessionExercise.exercise_id==source_id))).all()]
    exercise.tracking_profile = _bodyweight_profile()
    await db.commit()
    seconds = _fact(_bodyweight_profile(),30)
    _, _, uid = await _sync_finished(client,db,source_id,seconds)
    from api.services.progression.metric_repository import load_metric_history_batch
    facts = (await load_metric_history_batch(db,owner,[source_id]))[source_id]
    assert len(facts)==1 and facts[0].snapshot == TrackingSetSnapshot.model_validate(seconds)
    # Actual routine dispatch reads persisted history, not a fabricated golden ctx.
    routine = await client.post('/workout-routines',json={'name':'Legacy plank separation','exercises':[
        {'exercise_id':source_id,'order_index':0,'target_sets':2,'set_kinds':['normal','normal'],
         'tracking_prescription':{'range':{'minimum':20,'maximum':60,'increment':5},
             'equipment':{'context':seconds['equipment_context'],'loads':[{'mode':'bodyweight'}]}}}]})
    assert routine.status_code == 201, routine.text
    start = await client.post(f"/workout-routines/{routine.json()['id']}/start")
    assert start.status_code == 201, start.text
    prescription = start.json()['exercises'][0]['prescription']
    assert prescription['sets'][0]['target']['metric']=='seconds'
    assert prescription['sets'][0]['target']['value']==35
    assert prescription['sets'][1]['target'] is None
    await rebuild_user(db,owner)
    records = await active_records(db,owner,source_id,'all')
    assert [(p['set_uuid'],p['metric'],p['dose']['value'],p['dose']['source']) for p in records['tracking']['frontier']] == [(uid,'seconds',30.,'credited_target')]
    assert records['tracking']['events'] == []
    facts = await load_facts(db,owner,AnalyticsQuery(period='all'),exercise_ids={source_id})
    legacy_facts = [r for r in facts.graph_sets if r.performance_snapshot is None]
    assert any(r.set_id==legacy_id and r.reps==999 for r in legacy_facts)
    assert all(tracking_point(r) is None for r in legacy_facts)
    native = [tracking_point(r) for r in facts.graph_sets if r.performance_snapshot is not None]
    assert len(native)==1 and native[0].set_uuid==uid and native[0].dose.value==30
    db.expire_all()
    for ident,weight,reps,old_snapshot in before:
        old = await db.get(WorkoutSessionSet,ident)
        assert (old.weight,old.reps,old.performance_snapshot)==(weight,reps,old_snapshot)
    await _assert_persisted_channels(db,owner,[source_id],1,'unavailable')


async def _assert_incomplete_mechanics(client, db, exercise, owner):
    from api.services.fatigue.service import load_tracking_events, summarize_tracking_events, compute_readiness
    from api.schemas.exercise_tracking import P111_FATIGUE_MODEL_VERSION
    from api.services.readiness.verdict import comparable_fatigue_periods
    import json
    from pathlib import Path
    golden = json.loads((Path(__file__).parents[1]/'fixtures/p111_tracking_golden.json').read_text())
    weighted = deepcopy(golden['fatigue'][0]['snapshot'])
    source_id = exercise.id
    now = datetime.now(timezone.utc)
    # Long enough history makes absence of known B a coverage issue, not merely
    # a cold start. Both prior canonical facts have genuinely supported mechanics.
    saved=[]
    for days in (20,2):
        if weighted['target']:
            weighted['target']['assignment_id']=str(uuid4())
        saved.append(await _sync_finished(client,db,source_id,TrackingSetSnapshot.model_validate(weighted).model_dump(mode='json'),at=now-timedelta(days=days)))
    previous = summarize_tracking_events(await load_tracking_events(db,owner,now=now,
        model_version=P111_FATIGUE_MODEL_VERSION),now=now)
    assert previous.mechanical.status=='complete' and previous.mechanical.value>0
    assert previous.mechanical.coverage.eligible==previous.mechanical.coverage.total==2
    assert 'incomplete_coverage' not in previous.comparability.reason_codes
    assert previous.comparability.can_postpone_deload is True
    # Replace the most recent supported weight×reps observation with a genuine
    # unknown-dose sled fact via revisioned history HTTP. Do not pass fake None
    # mechanics into the calculator or manufacture a physical zero.
    latest = await db.scalar(select(WorkoutSession).join(WorkoutSessionExercise).where(
        WorkoutSessionExercise.exercise_id==source_id).order_by(WorkoutSession.started_at.desc()))
    wid = latest.id
    draft = (await client.get(f'/workouts/history/{wid}/draft')).json()
    for ex in draft['exercises']: ex.pop('exercise_name',None)
    sled = deepcopy(next(c['snapshot'] for c in golden['regional'] if c['snapshot']['profile']['weight_basis']=='plates_only'))
    sled['target'].update(assignment_id=str(uuid4()),value=30)
    sled['result'].update(goal_met=False,actual_reps=None,actual_seconds=None)
    sled['equipment_context']['physical_key']='acceptance:sled:plates'
    draft['exercises'][0]['sets'][0]['performance_snapshot']=TrackingSetSnapshot.model_validate(sled).model_dump(mode='json')
    corrected = await client.patch(f'/workouts/{wid}/history',json=draft)
    assert corrected.status_code==200,corrected.text
    db.expire_all()
    loaded = await load_tracking_events(db,owner,now=now,model_version=P111_FATIGUE_MODEL_VERSION)
    current = summarize_tracking_events(loaded,now=now)
    assert current.mechanical.status=='partial'
    assert current.mechanical.coverage.eligible==1 and current.mechanical.coverage.total==2
    assert 0 < current.mechanical.value < previous.mechanical.value
    assert current.comparability.channels['A']=='complete'
    assert 'unknown' in current.quality['dose_sources']
    assert 'incomplete_coverage' in current.comparability.reason_codes
    assert any(r.value_cu is None and r.dose_source=='unknown' for e in loaded.events for r in e.regions)
    assert current.comparability.can_postpone_deload is False
    assert not comparable_fatigue_periods(current,previous.comparison_identity,owner_id=owner)
    response = await client.get('/progress/readiness')
    assert response.status_code==200,response.text
    body=response.json()
    assert body['tracking']['mechanical']['status']=='partial'
    assert body['tracking']['mechanical']['coverage']=={'eligible':1,'total':2}
    assert body['tracking']['comparability']['can_postpone_deload'] is False
    # Feed actual persisted report eligibility into the actual periodization
    # decision seam, with a large calculated drop that would otherwise postpone.
    from api.services.periodization.types import FatigueSignal,DecisionInput,BlockPosition
    from api.services.periodization.decide import decide
    report=await compute_readiness(db,owner,now=now)
    assert report.can_postpone_deload is False
    ratio=current.mechanical.value/previous.mechanical.value
    from api.services.periodization.params import POSTPONE_CHRONIC_RATIO,KIND_POSTPONE_DELOAD
    assert ratio < POSTPONE_CHRONIC_RATIO
    inp=DecisionInput(position=BlockPosition(2,'medium',2,4,10,1,False,False),
        fatigue=FatigueSignal(chronic_level=current.mechanical.value,
            chronic_at_block_start=previous.mechanical.value,
            can_postpone_deload=report.can_postpone_deload),workouts_to_planned_deload=1)
    assert not any(p.kind==KIND_POSTPONE_DELOAD for p in decide(inp))
    from dataclasses import replace
    counterfactual=replace(inp,fatigue=replace(inp.fatigue,can_postpone_deload=True))
    assert any(p.kind==KIND_POSTPONE_DELOAD for p in decide(counterfactual))
    await rebuild_user(db,owner)
    records=await active_records(db,owner,source_id,'all')
    assert [(p['set_uuid'],p['metric'],p['dose']['source']) for p in records['tracking']['frontier']] == [(saved[0][2],'reps','actual')]
    assert records['tracking']['events']==[]
    assert all(p['set_uuid']!=saved[1][2] for p in records['tracking']['frontier'])
    db.expire_all()
    assert (await db.get(WorkoutSessionSet,saved[0][1])).performance_snapshot==TrackingSetSnapshot.model_validate(weighted).model_dump(mode='json')
    assert (await db.get(WorkoutSessionSet,saved[1][1])).performance_snapshot==TrackingSetSnapshot.model_validate(sled).model_dump(mode='json')
    await _assert_persisted_channels(db,owner,[source_id],2,'partial')


@pytest.mark.asyncio
async def test_creation_disabled_still_accepts_supported_outbox(client, seeded_history, monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'false')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'true')
    value = TrackingSetSnapshot.model_validate(snapshot()).model_dump(mode='json')
    body = sync_snapshot(seeded_history.id, sets=[dict(client_uuid=str(uuid4()), set_number=1,
        performance_snapshot=value, expected_performance_revision=0)])
    # A new sync UUID is accepted after disable: client dates are not authority.
    response = await client.post('/sync/workouts', json=body)
    assert response.status_code == 200, response.text
    exercise = response.json()['workout']['exercises'][0]
    assert exercise['sets'][0]['performance_snapshot'] == value
    create = await client.post(f"/workout-session-exercises/{exercise['id']}/sets", json={
        'performance_snapshot': value, 'expected_performance_revision': 0})
    assert create.status_code == 409


@pytest.mark.asyncio
async def test_historical_http_correction_changes_recommendation_and_frontier(client,db,test_user,fresh_exercise,monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED','true')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','true')
    value=snapshot(30,load={'mode':'bodyweight'},physical='floor')
    value['profile']['allowed_modes']=['bodyweight']
    fresh_exercise.tracking_profile=value['profile']
    await db.commit()
    config={'range':{'minimum':20,'maximum':60,'increment':5},
        'equipment':{'context':value['equipment_context'],'loads':[{'mode':'bodyweight'}]}}
    body=sync_snapshot(fresh_exercise.id,sets=[dict(client_uuid=str(uuid4()),set_number=1,
        performance_snapshot=value,expected_performance_revision=0)])
    body.update(status='finished',finished_at=datetime.now(timezone.utc).isoformat())
    saved=await client.post('/sync/workouts',json=body)
    assert saved.status_code==200,saved.text
    wid=saved.json()['workout']['id']
    routine=await client.post('/workout-routines',json={'name':'Acceptance correction','exercises':[
        {'exercise_id':fresh_exercise.id,'order_index':0,'target_sets':1,'set_kinds':['normal'],'tracking_prescription':config}]})
    assert routine.status_code==201,routine.text
    started=await client.post(f"/workout-routines/{routine.json()['id']}/start")
    assert started.status_code==201,started.text
    assert started.json()['exercises'][0]['prescription']['sets'][0]['target']['value']==35
    await client.post(f"/workouts/{started.json()['id']}/finish")
    draft=(await client.get(f'/workouts/history/{wid}/draft')).json()
    for ex in draft['exercises']: ex.pop('exercise_name',None)
    changed=draft['exercises'][0]['sets'][0]['performance_snapshot']
    changed['target'].update(assignment_id=str(uuid4()),value=40)
    changed['result']['actual_seconds']=40
    correction=await client.patch(f'/workouts/{wid}/history',json=draft)
    assert correction.status_code==200,correction.text
    next_workout=await client.post(f"/workout-routines/{routine.json()['id']}/start")
    assert next_workout.status_code==201,next_workout.text
    assert next_workout.json()['exercises'][0]['prescription']['sets'][0]['target']['value']==45
    await rebuild_user(db,test_user.id)
    records=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert records['tracking']['frontier'][0]['dose']['value']==40


@pytest.mark.asyncio
async def test_native_analytics_query_budget_one_and_twenty_exercises(db, test_user):
    set_id, band_id = uuid4(), uuid4()
    archived=datetime.now(timezone.utc)-timedelta(days=1)
    db.add(BandSet(id=set_id,app_user_id=test_user.id,name='archived',ownership='personal',deleted_at=archived))
    await db.flush()
    db.add(BandSetOrderVersion(set_id=set_id,order_revision=1,band_ids=[str(band_id)]))
    load={'mode':'band_assistance','band':{'set_id':str(set_id),'band_id':str(band_id),
        'order_revision':1,'position':0,'label':'saved'}}
    snap=snapshot(30,metric='reps',load=load)
    exs=[Exercise(name=f'native-{uuid4()}',category='base',main_muscle_group='chest',
        difficulty='beginner',equipment_needed=[],source='custom',app_user_id=test_user.id) for _ in range(20)]
    db.add_all(exs)
    workout=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',
        started_at=archived,finished_at=archived+timedelta(hours=1))
    db.add(workout);await db.flush()
    for ex in exs:
        inst=WorkoutSessionExercise(workout_session_id=workout.id,exercise_id=ex.id,order_index=0)
        db.add(inst);await db.flush()
        db.add_all([WorkoutSessionSet(workout_session_exercise_id=inst.id,set_number=i,
            set_type='normal',is_completed=False,performance_snapshot=snap,client_uuid=str(uuid4())) for i in range(1,4)])
    await db.commit()
    counts=[]
    for size in (1,20):
        statements=[]
        def capture(conn,cursor,sql,params,context,many): statements.append(sql)
        event.listen(engine.sync_engine,'before_cursor_execute',capture)
        try:
            facts=await load_facts(db,test_user.id,AnalyticsQuery(period='all'),exercise_ids={e.id for e in exs[:size]})
        finally:
            event.remove(engine.sync_engine,'before_cursor_execute',capture)
        counts.append(len(statements))
        assert len(facts.graph_sets)==size*3
        assert facts.band_orders[(set_id,1)]==(band_id,)
        assert all(f.set_uuid for f in facts.graph_sets)
    assert counts==[7,7]


@pytest.mark.asyncio
async def test_native_rebuild_reuses_revision_generation_and_corrects_history(db,test_user,fresh_exercise):
    rows=[]
    for index,value in enumerate((30,40)):
        at=datetime.now(timezone.utc)-timedelta(days=3-index)
        workout=WorkoutSession(app_user_id=test_user.id,source='free',status='finished',started_at=at,finished_at=at+timedelta(hours=1))
        db.add(workout);await db.flush()
        inst=WorkoutSessionExercise(workout_session_id=workout.id,exercise_id=fresh_exercise.id,order_index=0)
        db.add(inst);await db.flush()
        fact=WorkoutSessionSet(workout_session_exercise_id=inst.id,set_number=1,set_type='normal',
            is_completed=False,performance_snapshot=snapshot(value),client_uuid=str(uuid4()))
        db.add(fact);await db.flush();rows.append(fact.id)
    await mark_dirty(db,test_user.id);await db.commit()
    built=await rebuild_user(db,test_user.id)
    payload=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert payload['rules_version']=='p1-08-v1'
    assert payload['tracking']['tracking_rules_version']=='p1-11-records-v1'
    assert len(payload['tracking']['events'])==1
    await db.commit()
    repeated=await rebuild_user(db,test_user.id)
    assert repeated['generation']==built['generation']
    await db.execute(update(WorkoutSessionSet).where(WorkoutSessionSet.id==rows[0]).values(performance_snapshot=snapshot(50)))
    await mark_dirty(db,test_user.id);await db.commit()
    corrected=await rebuild_user(db,test_user.id)
    assert corrected['generation']!=built['generation']
    payload=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert payload['tracking']['events']==[]
    assert payload['tracking']['frontier'][0]['dose']['value']==50
    # A pre-P1-11 generation at the same source revision must be upgraded once.
    payload.pop('tracking')
    await db.execute(update(AnalyticsRecordProjection).where(
        AnalyticsRecordProjection.app_user_id==test_user.id,
        AnalyticsRecordProjection.generation==corrected['generation']).values(payload=payload))
    await db.execute(update(AnalyticsState).where(AnalyticsState.app_user_id==test_user.id).values(cursor={}))
    await db.commit()
    upgraded=await rebuild_user(db,test_user.id)
    payload=await active_records(db,test_user.id,fresh_exercise.id,'all')
    assert 'tracking' in payload
    assert upgraded['generation']!=corrected['generation']
    assert upgraded['source_revision']==corrected['source_revision']
    await db.commit()
    repeated_upgrade=await rebuild_user(db,test_user.id)
    assert repeated_upgrade['generation']==upgraded['generation']
