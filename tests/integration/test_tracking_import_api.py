from datetime import datetime, timezone, timedelta
from uuid import uuid4
import pytest
from sqlalchemy import select, func
from api.services.models import WorkoutSession, WorkoutSessionExercise, WorkoutSessionSet
from api.services.csv_export import collect_export_rows, iter_csv, columns_for
from api.services.csv_import import parse_csv
from api.services.import_service import import_workouts, ExerciseResolver, existing_import_keys
from tests.test_tracking_custom_import import fact


@pytest.mark.asyncio
async def test_actual_versioned_database_roundtrip_and_idempotency(client, db, test_user, fresh_exercise, monkeypatch):
    monkeypatch.setenv('P108_ANALYTICS_ENABLED', 'true')
    snapshot = fact()
    band = dict(set_id=str(uuid4()), band_id=str(uuid4()), order_revision=4, position=2,
                label='Original band', nominal_min_kg=10, nominal_max_kg=20)
    snapshot['profile'].update(load_family='bodyweight', allowed_modes=['band_assistance'], weight_basis='body_components')
    for load in (snapshot['target']['load'], snapshot['result']['load']):
        load.clear(); load.update(mode='band_assistance', band=band)
    snapshot['result'].update(effort_source='mode_default', effort_level='medium')
    started = datetime(2026, 10, 20, 12, tzinfo=timezone.utc)
    mass = dict(schema_version=1, body_mass=dict(schema_version=1, weight_kg=77, measured_on='2026-10-19',
        source='manual', captured_at='2026-10-20T11:00:00Z'))
    workout = WorkoutSession(app_user_id=test_user.id, source='free', status='finished',
        started_at=started, finished_at=started+timedelta(hours=1), analytics_snapshot=mass)
    db.add(workout); await db.flush()
    exercise = WorkoutSessionExercise(workout_session_id=workout.id, exercise_id=fresh_exercise.id, order_index=1)
    db.add(exercise); await db.flush()
    uid=str(uuid4())
    db.add(WorkoutSessionSet(workout_session_exercise_id=exercise.id, set_number=1, set_type='normal',
        client_uuid=uid, performance_snapshot=snapshot, performance_revision=8, is_completed=True))
    await db.commit()
    rows = await collect_export_rows(db, test_user.id, 'kg')
    response=await client.get('/data/export?format=strong')
    assert response.status_code==422,response.text
    parsed = parse_csv(''.join(iter_csv(rows, columns_for('full'))))
    assert parsed.workouts[0].exercises[0].sets[0].performance_snapshot == snapshot
    resolver = ExerciseResolver(db, test_user.id)
    skip=set()
    assert await import_workouts(db, test_user.id, parsed.workouts, resolver, skip) == (1,0,0)
    await db.commit()
    saved = (await db.scalars(select(WorkoutSessionSet).join(WorkoutSessionExercise).join(WorkoutSession)
        .where(WorkoutSession.app_user_id==test_user.id, WorkoutSession.import_key==parsed.workouts[0].import_key))).one()
    assert saved.performance_snapshot == snapshot
    assert saved.performance_revision == 8 and saved.client_uuid == uid
    assert saved.reps is None and saved.weight is None and saved.is_completed
    assert saved.setup_id is None
    imported = await db.scalar(select(WorkoutSession).where(WorkoutSession.import_key==parsed.workouts[0].import_key))
    assert imported.analytics_snapshot['body_mass']['measured_on'] == '2026-10-19'
    assert imported.analytics_snapshot['body_mass']['captured_at'].startswith('2026-10-20T11:00:00')
    reloaded_keys=await existing_import_keys(db,test_user.id,[parsed.workouts[0].import_key])
    assert await import_workouts(db,test_user.id,parsed.workouts,resolver,reloaded_keys)==(0,1,0)
    assert await db.scalar(select(func.count()).select_from(WorkoutSessionSet).where(WorkoutSessionSet.client_uuid==uid)) == 2
    # Imported identities cannot establish physical recommendation basis.
    from api.services.progression.metric_repository import load_metric_history_batch
    history = await load_metric_history_batch(db,test_user.id,[fresh_exercise.id])
    assert len(history[fresh_exercise.id]) == 1


@pytest.mark.asyncio
async def test_added_bodyweight_never_enters_legacy_scalar_achievements(client, db, test_user, fresh_exercise):
    from api.services.progression.records_repository import rebuild_records
    from tests.integration.test_p114_records_repository import _finished_workout, _records_of
    await _finished_workout(db,test_user,fresh_exercise,days_ago=1,weight=20,reps=10)
    row = (await db.scalars(select(WorkoutSessionSet).join(WorkoutSessionExercise).join(WorkoutSession)
        .where(WorkoutSession.app_user_id==test_user.id))).one()
    snapshot=fact()
    snapshot['profile'].update(metric='reps',load_family='bodyweight',allowed_modes=['added_weight'],weight_basis='body_components')
    snapshot['target']=None
    snapshot['result']=dict(state='performed',load=dict(mode='added_weight',weight_kg=20),actual_reps=10,effort_level='medium',effort_source='user')
    row.performance_snapshot=snapshot
    await db.commit()
    await rebuild_records(db,test_user.id,[fresh_exercise.id])
    assert (await _records_of(db,fresh_exercise.id))['weight_at_reps']=={}
    response=await client.get('/progress/achievements')
    assert response.status_code==200 and response.json()==[]
    history=await client.get(f'/exercises/{fresh_exercise.id}/history')
    assert history.status_code==200,history.text
    assert history.json()[0]['total_volume']==0
    from api.services.reports.metrics import compute_volume_metric
    from datetime import date
    summary=await compute_volume_metric(db,test_user.id,date(2026,1,1),date(2027,1,1),None)
    assert summary.tonnage_kg==0
    await db.commit()


@pytest.mark.asyncio
async def test_custom_creation_profile_reaches_catalog_detail(client):
    profile=fact()['profile'];profile['source']='inferred'
    payload=dict(name='Task20 explicit custom', main_muscle_group='Грудь', tracking_profile=profile, client_uuid=str(uuid4()))
    missing=await client.post('/exercises',json={k:v for k,v in payload.items() if k!='tracking_profile'})
    assert missing.status_code==422
    invalid=await client.post('/exercises',json={**payload,'tracking_profile':{**profile,'weight_basis':'per_implement','implement_count':None}})
    assert invalid.status_code==422
    invalid=await client.post('/exercises',json={**payload,'tracking_profile':{**profile,'metric':'steps','weight_basis':'total','implement_count':2}})
    assert invalid.status_code==422
    carry=await client.post('/exercises',json={**payload,'name':'Task20 two implement carry','client_uuid':str(uuid4()),'tracking_profile':{**profile,'metric':'steps','weight_basis':'per_implement','implement_count':2}})
    assert carry.status_code==201 and carry.json()['tracking_profile']['implement_count']==2
    created=await client.post('/exercises',json=payload)
    assert created.status_code==201,created.text
    item=created.json()
    assert item['tracking_profile']['source']=='user_confirmed'
    repeated=await client.post('/exercises',json=payload)
    assert repeated.json()['id']==item['id']
    detail=await client.get(f"/exercises/{item['id']}")
    assert detail.status_code==200,detail.text
    assert detail.json()['tracking_profile']==item['tracking_profile']
    catalog=await client.get('/exercises/search')
    assert next(e for e in catalog.json() if e['id']==item['id'])['tracking_profile']==item['tracking_profile']


@pytest.mark.asyncio
async def test_import_future_mass_is_rejected_and_unknown_mass_stays_unknown(db,test_user,fresh_exercise,monkeypatch):
    from api.services.csv_import import ParsedWorkout, ParsedExercise, ParsedSet
    from fastapi import HTTPException
    monkeypatch.setenv('P108_ANALYTICS_ENABLED','true')
    started=datetime(2026,10,20,12)
    workout=ParsedWorkout(started_at=started,name='Imported',import_key='future-mass-'+str(uuid4()),duration_seconds=60,
        exercises=[ParsedExercise(name=fresh_exercise.name,exercise_id=fresh_exercise.id,sets=[ParsedSet(set_order=1,reps=5)])])
    resolver=ExerciseResolver(db,test_user.id)
    assert await import_workouts(db,test_user.id,[workout],resolver,set())==(1,0,0)
    saved=await db.scalar(select(WorkoutSession).where(WorkoutSession.import_key==workout.import_key))
    assert saved.analytics_snapshot is None
    workout.import_key='future-mass-'+str(uuid4())
    workout.analytics_snapshot=dict(schema_version=1,body_mass=dict(schema_version=1,weight_kg=99,
        measured_on='2026-10-21',source='manual',captured_at='2026-10-21T12:00:00Z'))
    with pytest.raises(HTTPException) as error:
        await import_workouts(db,test_user.id,[workout],resolver,set())
    assert error.value.status_code==422
    await db.rollback()
