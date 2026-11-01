from datetime import datetime, timezone
from uuid import uuid4
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('metric', ['seconds', 'steps'])
@pytest.mark.parametrize('unavailable', [False, True])
async def test_free_add_and_sync_use_current_context_and_full_history(client, fresh_exercise, db, monkeypatch, metric, unavailable):
    monkeypatch.setenv('P111_TRACKING_ENABLED', '1')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', '1')
    profile = dict(schema_version=1, metric=metric, load_family='bodyweight', allowed_modes=['bodyweight'],
        weight_basis='none', execution_kind='static', regional_profile=dict(known=False, regions={}, source='test', revision=1), source='test', revision=1)
    if unavailable:
        profile.update(load_family='external',allowed_modes=['external_weight'],weight_basis='per_implement',implement_count=2,equipment_requirements=['dumbbell'])
    physical = 'portable:dumbbell:per_implement:2' if unavailable else 'portable::none:1'
    load = {'mode':'external_weight','weight_kg':10} if unavailable else {'mode':'bodyweight'}
    fresh_exercise.tracking_profile = profile
    fresh_exercise.equipment_needed = profile.get('equipment_requirements') or []
    await db.commit()
    started = await client.post('/workouts/start', json={'source':'free'})
    added = await client.post(f"/workouts/{started.json()['id']}/exercises", json={'exercise_id':fresh_exercise.id})
    assert added.status_code == 200, added.text
    first = added.json()['exercises'][0]
    assert first['tracking_defaults']['equipment']['context']['physical_key'] == physical
    assert first['prescription']['sets'][0]['target'] is None
    target = dict(assignment_id=str(uuid4()),metric=metric,value=30,load=load,target_rir=2)
    snapshot = dict(schema_version=1,profile=profile,equipment_context=first['tracking_defaults']['equipment']['context'],target=target,
        result=dict(state='performed',goal_met=True,load=load,effort_level='medium',effort_source='user'))
    if metric == 'seconds':
        snapshot['result']['actual_seconds'] = 30
    saved = await client.post(f"/workout-session-exercises/{first['id']}/sets", json={'performance_snapshot':snapshot,'expected_performance_revision':0})
    assert saved.status_code == 200, saved.text
    finished = await client.post(f"/workouts/{started.json()['id']}/finish")
    assert finished.status_code == 200, finished.text
    # A newly installed client has no canonical history locally and sends no_basis.
    no_basis = first['prescription']
    payload = dict(client_uuid=str(uuid4()),source='free',status='active',started_at=datetime.now(timezone.utc).isoformat(),
        exercises=[dict(client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,order_index=0,prescription=no_basis,sets=[])])
    synced = await client.post('/sync/workouts',json=payload)
    assert synced.status_code == 200, synced.text
    loaded = await client.get(f"/workouts/{synced.json()['workout']['id']}")
    assert loaded.status_code == 200, loaded.text
    current = loaded.json()['exercises'][0]
    recent = await client.get('/exercises/last-for-context')
    assert recent.status_code == 200,recent.text
    card=next(item for item in recent.json()['exercises'] if item['exercise_id']==fresh_exercise.id)
    assert card['tracking_profile']['metric']==metric
    assert card['source'] in ('custom','global')
    assert card['equipment_needed']==(profile.get('equipment_requirements') or [])
    assert current['tracking_defaults']['equipment']['context'] == first['tracking_defaults']['equipment']['context']
    if unavailable:
        assert current['prescription']['sets'][0]['target'] is None
    else:
        assert current['prescription']['sets'][0]['target']['value'] == 35
    # A stale no_basis replay cannot remove the server assignment.
    # Creation rollback still accepts already queued defaults/assignments/facts.
    monkeypatch.setenv('P111_TRACKING_ENABLED','0')
    payload['exercises'][0]['tracking_defaults']=current['tracking_defaults']
    again = await client.post('/sync/workouts',json=payload)
    assert again.status_code == 200, again.text
    reloaded = await client.get(f"/workouts/{synced.json()['workout']['id']}")
    assert reloaded.json()['exercises'][0]['prescription'] == current['prescription']
    # A user's pending assignment and then performed fact survive sync unchanged.
    manual = {**target, 'assignment_id':str(uuid4()), 'value':25}
    pending = dict(schema_version=1,profile=profile,equipment_context=first['tracking_defaults']['equipment']['context'],target=manual,result={'state':'pending'})
    row = dict(client_uuid=str(uuid4()),set_number=1,performance_snapshot=pending,expected_performance_revision=0,is_completed=False)
    payload['exercises'][0]['sets'] = [row]
    saved_pending = await client.post('/sync/workouts',json=payload)
    assert saved_pending.status_code == 200, saved_pending.text
    exercise = saved_pending.json()['workout']['exercises'][0]
    assert exercise['prescription'] == current['prescription']
    assert exercise['sets'][0]['performance_snapshot']['target']['assignment_id'] == manual['assignment_id']
    performed = {**pending,'result':dict(state='performed',goal_met=True,load=load,effort_level='medium',effort_source='user')}
    if metric == 'seconds':
        performed['result']['actual_seconds'] = 25
    row.update(performance_snapshot=performed,expected_performance_revision=exercise['sets'][0]['performance_revision'],is_completed=True)
    saved_fact = await client.post('/sync/workouts',json=payload)
    assert saved_fact.status_code == 200, saved_fact.text
    fact = saved_fact.json()['workout']['exercises'][0]
    assert fact['prescription'] == current['prescription']
    assert fact['sets'][0]['performance_snapshot']['target']['assignment_id'] == manual['assignment_id']
    assert fact['sets'][0]['performance_snapshot']['result']['goal_met'] is True


@pytest.mark.asyncio
@pytest.mark.parametrize('creation,accept', [('0','1'),('0','0'),('1','0')])
async def test_free_auto_creation_respects_rollout_without_blocking_plain_add(client, fresh_exercise, db, monkeypatch, creation, accept):
    monkeypatch.setenv('P111_TRACKING_ENABLED',creation)
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1',accept)
    fresh_exercise.tracking_profile=dict(schema_version=1,metric='seconds',load_family='bodyweight',allowed_modes=['bodyweight'],
        weight_basis='none',execution_kind='static',regional_profile=dict(known=False,regions={},source='test',revision=1),source='test',revision=1)
    await db.commit()
    if creation == '0':
        started=await client.post('/workouts/start',json={'source':'free'})
        added=await client.post(f"/workouts/{started.json()['id']}/exercises",json={'exercise_id':fresh_exercise.id})
        assert added.status_code == 200,added.text
        current=added.json()['exercises'][0]
        assert current['tracking_defaults'] is None
        assert current['prescription'] is None
        finish=await client.post(f"/workouts/{started.json()['id']}/finish")
        assert finish.status_code == 200,finish.text
    payload=dict(client_uuid=str(uuid4()),source='free',status='active',started_at=datetime.now(timezone.utc).isoformat(),
        exercises=[dict(client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,order_index=0,sets=[])])
    synced=await client.post('/sync/workouts',json=payload)
    assert synced.status_code == 200,synced.text
    current=synced.json()['workout']['exercises'][0]
    assert current['tracking_defaults'] is None
    assert current['prescription'] is None

