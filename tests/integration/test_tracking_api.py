from copy import deepcopy
from uuid import uuid4
import pytest
from sqlalchemy import select
from api.services.models import WorkoutSessionSet
from tests.test_tracking_writes import sample
from tests.integration.test_machine_mode_sync import snapshot

pytestmark = pytest.mark.asyncio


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
