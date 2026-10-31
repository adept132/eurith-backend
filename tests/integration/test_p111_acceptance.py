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
    ('metric_replacement', 'no_basis'),
    ('offline', 'success'),
    ('legacy_plank_reps', 'success'),
    ('incomplete_mechanics', 'steps_40'),
]


@pytest.mark.asyncio
@pytest.mark.parametrize('name,golden_name', SCENARIOS, ids=[s[0] for s in SCENARIOS])
async def test_p111_twelve_scenarios(name, golden_name, client, db, seeded_history, monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'true')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'true')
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
    body = sync_snapshot(seeded_history.id, sets=[dict(client_uuid=uuid, set_number=1,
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
