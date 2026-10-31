from copy import deepcopy
from uuid import uuid4
import pytest
from sqlalchemy import select
from api.services.models import WorkoutSessionSet
from tests.test_tracking_writes import sample
from tests.integration.test_machine_mode_sync import snapshot

pytestmark = pytest.mark.asyncio


async def test_full_offline_defaults_drain_during_rollback(client, seeded_history, monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'false')
    body = snapshot(seeded_history.id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1,
        'performance_snapshot': sample(), 'expected_performance_revision': 0}])
    defaults = {'range': {'minimum': 20, 'maximum': 60, 'increment': 5}}
    body['exercises'][0]['tracking_defaults'] = defaults
    first = await client.post('/sync/workouts', json=body)
    assert first.status_code == 200, first.text
    replay = await client.post('/sync/workouts', json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()['workout']['exercises'][0]['tracking_defaults'] == defaults
    assert replay.json()['workout']['exercises'][0]['sets'][0]['performance_revision'] == 1
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'false')
    body['client_uuid'] = str(uuid4())
    body['exercises'][0]['client_uuid'] = str(uuid4())
    body['exercises'][0]['sets'][0]['client_uuid'] = str(uuid4())
    assert (await client.post('/sync/workouts', json=body)).status_code == 409


@pytest.fixture(autouse=True)
def tracking_on(monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'true')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'true')


async def create(client, exercise_id):
    body = snapshot(exercise_id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1,
        'performance_snapshot': sample(), 'expected_performance_revision': 0}])
    response = await client.post('/sync/workouts', json=body)
    assert response.status_code == 200, response.text
    return body, response.json()['workout']['exercises'][0]['sets'][0]


async def test_stale_revision_is_atomic(client, db, seeded_history):
    body, row = await create(client, seeded_history.id)
    assert row['performance_snapshot'] is not None and row['performance_revision'] == 1
    first_snapshot = row['performance_snapshot']
    changed = deepcopy(sample())
    changed['target']['value'] = 40
    conflict = await client.patch(f"/workout-session-sets/{row['id']}", json={
        'performance_snapshot': changed, 'expected_performance_revision': 0, 'is_completed': False})
    db.expire_all()
    reloaded = await db.scalar(select(WorkoutSessionSet).where(WorkoutSessionSet.id == row['id']))
    assert conflict.status_code == 409 and reloaded.performance_snapshot == first_snapshot
    assert reloaded.is_completed and reloaded.performance_revision == 1


async def test_legacy_omission_preserves_snapshot(client, db, seeded_history):
    body, row = await create(client, seeded_history.id)
    legacy = deepcopy(body)
    item = legacy['exercises'][0]['sets'][0]
    item.pop('performance_snapshot')
    item.pop('expected_performance_revision')
    item['performance_snapshot'] = None
    preserved = await client.post('/sync/workouts', json=legacy)
    assert preserved.status_code == 200, preserved.text
    saved = preserved.json()['workout']['exercises'][0]['sets'][0]
    assert saved['performance_snapshot'] == row['performance_snapshot']
    item['weight'] = 99
    rejected = await client.post('/sync/workouts', json=legacy)
    assert rejected.status_code == 409 and rejected.json()['detail']['error'] == 'tracking_context_required'


async def test_replay_repeat_and_capabilities(client, seeded_history, monkeypatch):
    body, row = await create(client, seeded_history.id)
    replay = await client.post('/sync/workouts', json=body)
    assert replay.status_code == 200, replay.text
    assert len(replay.json()['workout']['exercises'][0]['sets']) == 1
    repeated = await client.post(f"/workout-session-sets/{row['id']}/repeat", json={})
    assert repeated.status_code == 200, repeated.text
    pending = repeated.json()
    assert pending['performance_snapshot']['result']['state'] == 'pending'
    assert pending['performance_snapshot']['target'] == row['performance_snapshot']['target']
    assert pending['is_completed'] is False and pending['reps'] is None
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'false')
    caps = await client.get('/exercises/tracking-capabilities')
    assert caps.status_code == 200 and caps.json()['write_enabled'] is False
    denied_repeat = await client.post(f"/workout-session-sets/{row['id']}/repeat", json={})
    assert denied_repeat.status_code == 409, denied_repeat.text
    assert (await client.post('/sync/workouts', json=body)).status_code == 200


async def test_online_create_update_and_rollout_gates(client, seeded_history, monkeypatch):
    body, row = await create(client, seeded_history.id)
    existing = (await client.post('/sync/workouts', json=body)).json()['workout']['exercises'][0]
    url = f"/workout-session-exercises/{existing['id']}/sets"
    created = await client.post(url, json={'performance_snapshot': sample(), 'expected_performance_revision': 0})
    assert created.status_code == 200, created.text
    assert created.json()['client_uuid'] is not None
    assert created.json()['reps'] is None and created.json()['weight'] == '10.00'
    changed = sample()
    changed['result']['goal_met'] = False
    changed['target']['value'] = 40
    reused_id = await client.patch(f"/workout-session-sets/{row['id']}", json={
        'performance_snapshot': changed, 'expected_performance_revision': 1})
    assert reused_id.status_code == 409 and reused_id.json()['detail']['error'] == 'tracking_assignment_conflict'
    reused_sync = deepcopy(body)
    reused_sync['exercises'][0]['sets'][0].update(performance_snapshot=changed, expected_performance_revision=1)
    assert (await client.post('/sync/workouts', json=reused_sync)).status_code == 409
    changed['target']['assignment_id'] = str(uuid4())
    updated = await client.patch(f"/workout-session-sets/{row['id']}", json={
        'performance_snapshot': changed, 'expected_performance_revision': 1, 'reps': 999})
    assert updated.status_code == 200, updated.text
    assert updated.json()['reps'] is None and updated.json()['is_completed'] is True
    assert updated.json()['performance_revision'] == 2
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'false')
    denied = await client.post(url, json={'performance_snapshot': sample(), 'expected_performance_revision': 0})
    assert denied.status_code == 409
    assert (await client.post(url, json={'weight': 20, 'reps': 8})).status_code == 200
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'false')
    fresh = snapshot(seeded_history.id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1,
        'performance_snapshot': sample(), 'expected_performance_revision': 0}])
    assert (await client.post('/sync/workouts', json=fresh)).status_code == 409


async def test_invalid_contract_returns_422(client, seeded_history):
    bad = sample()
    bad['result']['actual_reps'] = 8
    body = snapshot(seeded_history.id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1,
        'performance_snapshot': bad, 'expected_performance_revision': 0}])
    assert (await client.post('/sync/workouts', json=body)).status_code == 422


async def test_history_draft_roundtrip_keeps_tracking(client, seeded_history):
    body, row = await create(client, seeded_history.id)
    from datetime import datetime, timedelta, timezone
    body['status'] = 'finished'
    body['finished_at'] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    finish = await client.post('/sync/workouts', json=body)
    assert finish.status_code == 200, finish.text
    wid = finish.json()['workout']['id']
    attempted_sync_edit = deepcopy(body)
    attempted_sync_edit['exercises'][0]['sets'][0]['performance_snapshot']['target']['value'] = 50
    attempted_sync_edit['exercises'][0]['sets'][0]['expected_performance_revision'] = 1
    denied_sync = await client.post('/sync/workouts', json=attempted_sync_edit)
    assert denied_sync.status_code == 409, denied_sync.text
    detail = await client.get(f"/exercises/{seeded_history.id}/history/{wid}")
    assert detail.status_code == 200, detail.text
    assert detail.json()['sets'][0]['performance_snapshot'] == row['performance_snapshot']
    last = await client.get(f"/exercises/{seeded_history.id}/last-performance")
    assert last.status_code == 200 and last.json()['sets'][0]['performance_snapshot'] == row['performance_snapshot']
    draft = await client.get(f'/workouts/history/{wid}/draft')
    assert draft.status_code == 200, draft.text
    saved = draft.json()
    for exercise in saved['exercises']:
        exercise.pop('exercise_name', None)
    changed = deepcopy(saved)
    changed['exercises'][0]['sets'][0]['performance_snapshot']['target']['value'] = 45
    reused_history = await client.patch(f'/workouts/{wid}/history', json=changed)
    assert reused_history.status_code == 409 and reused_history.json()['detail']['error'] == 'tracking_assignment_conflict'
    changed['exercises'][0]['sets'][0]['performance_snapshot']['target']['assignment_id'] = str(uuid4())
    corrected = await client.patch(f'/workouts/{wid}/history', json=changed)
    assert corrected.status_code == 200, corrected.text
    refreshed = (await client.get(f'/workouts/history/{wid}/draft')).json()
    assert refreshed['exercises'][0]['sets'][0]['performance_snapshot']['target']['value'] == 45
    assert refreshed['exercises'][0]['sets'][0]['expected_performance_revision'] == 2
    legacy = deepcopy(refreshed)
    for exercise in legacy['exercises']:
        exercise.pop('exercise_name', None)
    legacy['exercises'][0]['sets'][0].pop('performance_snapshot')
    legacy['exercises'][0]['sets'][0]['weight'] = 99
    denied = await client.patch(f'/workouts/{wid}/history', json=legacy)
    assert denied.status_code == 409, denied.text


async def test_tracking_context_ownership_checked_with_gate_off(client, db, test_user, seeded_history, monkeypatch):
    from api.services.models import AppUser
    from tests.integration.test_machine_mode_sync import configured
    stranger = AppUser(firebase_uid=f'p111-foreign-{uuid4()}', email=f'{uuid4()}@example.invalid')
    db.add(stranger)
    await db.flush()
    gym, setup, _ = await configured(db, stranger.id, seeded_history.id)
    body, row = await create(client, seeded_history.id)
    bad = sample()
    bad['equipment_context'].update(gym_profile_id=str(gym.id), setup_id=str(setup.id), load_mode='stack')
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'false')
    denied = await client.patch(f"/workout-session-sets/{row['id']}", json={
        'performance_snapshot': bad, 'expected_performance_revision': 1})
    assert denied.status_code == 404, denied.text
    await db.delete(stranger)
    await db.commit()


async def test_canonical_only_patch_recalculates_anomalies(client, seeded_history):
    value = sample()
    value['profile']['metric'] = value['target']['metric'] = 'reps'
    value['target']['value'] = value['result']['actual_reps'] = 8
    body = snapshot(seeded_history.id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1,
        'performance_snapshot': value, 'expected_performance_revision': 0}])
    created = await client.post('/sync/workouts', json=body)
    assert created.status_code == 200, created.text
    row = created.json()['workout']['exercises'][0]['sets'][0]
    assert row['is_anomalous'] is False
    value['result']['load']['weight_kg'] = 701
    flagged = await client.patch(f"/workout-session-sets/{row['id']}", json={
        'performance_snapshot': value, 'expected_performance_revision': 1})
    assert flagged.status_code == 200, flagged.text
    assert flagged.json()['is_anomalous'] is True
    assert 'unusual_weight' in flagged.json()['anomaly_review']['reason_codes']
    value['result']['load']['weight_kg'] = 10
    corrected = await client.patch(f"/workout-session-sets/{row['id']}", json={
        'performance_snapshot': value, 'expected_performance_revision': 2})
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()['is_anomalous'] is False
    assert 'unusual_weight' not in corrected.json()['anomaly_review']['reason_codes']


@pytest.mark.parametrize('metric', ['seconds', 'steps'])
@pytest.mark.parametrize('metadata', [{'set_type': 'drop'}, {'is_max_reps': True}])
async def test_native_combinations_rejected_across_write_paths(client, seeded_history, metric, metadata):
    from datetime import datetime, timedelta, timezone
    value = sample()
    value['profile']['metric'] = value['target']['metric'] = metric
    body = snapshot(seeded_history.id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1,
        'performance_snapshot': value, 'expected_performance_revision': 0}])
    created = await client.post('/sync/workouts', json=body)
    assert created.status_code == 200, created.text
    workout = created.json()['workout']
    exercise = workout['exercises'][0]
    row = exercise['sets'][0]
    invalid_create = await client.post(f"/workout-session-exercises/{exercise['id']}/sets", json={
        'performance_snapshot': value, 'expected_performance_revision': 0, **metadata})
    assert invalid_create.status_code == 422, invalid_create.text
    invalid_patch = await client.patch(f"/workout-session-sets/{row['id']}", json=metadata)
    assert invalid_patch.status_code == 422, invalid_patch.text
    invalid_sync = deepcopy(body)
    invalid_sync['exercises'][0]['sets'][0].update(metadata)
    assert (await client.post('/sync/workouts', json=invalid_sync)).status_code == 422
    # A legacy snapshot can omit the canonical data while changing only role flags.
    legacy_sync = deepcopy(invalid_sync)
    legacy_sync['exercises'][0]['sets'][0].pop('performance_snapshot')
    assert (await client.post('/sync/workouts', json=legacy_sync)).status_code == 422
    invalid_sync['client_uuid'] = str(uuid4())
    invalid_sync['exercises'][0]['client_uuid'] = str(uuid4())
    invalid_sync['exercises'][0]['sets'][0]['client_uuid'] = str(uuid4())
    assert (await client.post('/sync/workouts', json=invalid_sync)).status_code == 422
    body.update(status='finished', finished_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    finished = await client.post('/sync/workouts', json=body)
    assert finished.status_code == 200, finished.text
    draft = (await client.get(f"/workouts/history/{workout['id']}/draft")).json()
    for item in draft['exercises']:
        item.pop('exercise_name', None)
    draft['exercises'][0]['sets'][0].update(metadata)
    denied = await client.patch(f"/workouts/{workout['id']}/history", json=draft)
    assert denied.status_code == 422, denied.text
    draft['exercises'][0]['sets'][0].pop('performance_snapshot')
    denied_legacy = await client.patch(f"/workouts/{workout['id']}/history", json=draft)
    assert denied_legacy.status_code == 422, denied_legacy.text


@pytest.mark.parametrize('metric', ['seconds','steps','reps'])
async def test_saved_structural_role_sync_http_reload(client, db, seeded_history, metric):
    value=sample();value['profile']['metric']=value['target']['metric']=metric
    if metric=='reps': value['result'].update(actual_reps=30,actual_seconds=None)
    body=snapshot(seeded_history.id,sets=[{'client_uuid':str(uuid4()),'set_number':1,'performance_snapshot':value,'expected_performance_revision':0}])
    first=await client.post('/sync/workouts',json=body);assert first.status_code==200,first.text
    workout=first.json()['workout'];row=workout['exercises'][0]['sets'][0]
    body['base_version']=first.json()['sync_version']
    body['exercises'][0]['sets'][0].update(set_type='warmup',expected_performance_revision=1)
    response=await client.post('/sync/workouts',json=body);assert response.status_code==200,response.text
    reloaded=await client.get(f"/workouts/{workout['id']}");assert reloaded.status_code==200
    assert reloaded.json()['exercises'][0]['sets'][0]['set_type']=='warmup'
    patch={'set_type':'normal',**({'is_max_reps':True} if metric=='reps' else {})}
    restored=await client.patch(f"/workout-session-sets/{row['id']}",json=patch);assert restored.status_code==200,restored.text
    db.expire_all();saved=await db.get(WorkoutSessionSet,row['id']);assert saved.set_type=='normal'
    assert saved.performance_snapshot==row['performance_snapshot']
    assert bool(saved.is_max_reps)==(metric=='reps')


async def test_rollback_defaults_ownership_checked_before_disabled_gate(client, db, seeded_history, monkeypatch):
    from api.services.models import AppUser, GymProfile
    stranger=AppUser(firebase_uid=f'final-default-{uuid4()}',email=f'{uuid4()}@example.invalid')
    db.add(stranger);await db.flush()
    gym=GymProfile(id=uuid4(),app_user_id=stranger.id,name='Foreign',equipment=[],bars=[],discs=[],steps=[])
    db.add(gym);await db.commit()
    monkeypatch.setenv('P111_TRACKING_ENABLED','false');monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','false')
    body=snapshot(seeded_history.id,sets=[])
    body['exercises'][0]['tracking_defaults']={'equipment':{'context':{'physical_key':'pullup','gym_profile_id':str(gym.id)}}}
    response=await client.post('/sync/workouts',json=body)
    assert response.status_code==404,response.text
    await db.delete(stranger);await db.commit()
