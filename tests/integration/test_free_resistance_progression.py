"""Real API lifecycle: current resistance order/availability gates saved history."""
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4
import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['reordered', 'unavailable'])
async def test_free_resistance_history_respects_current_bands(client, fresh_exercise, db, monkeypatch, change):
    monkeypatch.setenv('P111_TRACKING_ENABLED', '1')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', '1')
    profile = dict(schema_version=1, metric='reps', load_family='band_resistance',
        allowed_modes=['band_resistance'], weight_basis='none', execution_kind='dynamic',
        equipment_requirements=['band'], regional_profile=dict(known=False, regions={}, source='test', revision=1),
        source='test', revision=1)
    fresh_exercise.tracking_profile = profile
    fresh_exercise.equipment_needed = ['band']
    await db.commit()
    gym, sid, weak, strong = map(str, [uuid4(), uuid4(), uuid4(), uuid4()])
    response = await client.put(f'/gym-profiles/{gym}', json=dict(name='Resistance audit', equipment=[], expected_revision=0))
    assert response.status_code == 200, response.text
    response = await client.put('/bands/sets', json=dict(id=sid, name='Resistance pair', ownership='personal', expected_revision=0,
        bands=[dict(id=weak,label='Weak',position=0), dict(id=strong,label='Strong',position=1)]))
    assert response.status_code == 200, response.text
    response = await client.put(f'/bands/availability/{gym}/{sid}', json=dict(default_bring=True,expected_revision=0))
    assert response.status_code == 200, response.text

    async def ordinary_add():
        # Start endpoint has no gym selector; use normal empty-workout sync to persist selected place.
        started = await client.post('/sync/workouts', json=dict(client_uuid=str(uuid4()),source='free',status='active',
            gym_profile_id=gym,started_at=datetime.now(timezone.utc).isoformat(),exercises=[]))
        assert started.status_code == 200, started.text
        wid = started.json()['workout']['id']
        added = await client.post(f"/workouts/{wid}/exercises", json=dict(exercise_id=fresh_exercise.id))
        assert added.status_code == 200, added.text
        return wid, added.json()['exercises'][0]

    wid, first = await ordinary_add()
    assert first['prescription']['sets'][0]['target'] is None
    load = next(l for l in first['tracking_defaults']['equipment']['loads'] if l['band']['band_id'] == weak)
    target = dict(assignment_id=str(uuid4()),metric='reps',value=12,load=load,target_rir=2)
    from api.schemas.exercise_tracking import TrackingTarget
    target = TrackingTarget.model_validate(target).model_dump(mode='json')
    fact = dict(schema_version=1,profile=profile,equipment_context=first['tracking_defaults']['equipment']['context'],target=target,
        result=dict(state='performed',actual_reps=12,load=load,effort_level='medium',effort_source='user'))
    response = await client.post(f"/workout-session-exercises/{first['id']}/sets", json=dict(performance_snapshot=fact,expected_performance_revision=0))
    assert response.status_code == 200, response.text
    assert (await client.post(f'/workouts/{wid}/finish')).status_code == 200
    # Positive control proves this is compatible, usable canonical history.
    control_id, control = await ordinary_add()
    got = control['prescription']['sets'][0]
    assert got['reason_code'] == 'load_up'
    assert got['target']['value'] == 6
    assert got['target']['load']['band']['band_id'] == strong
    assert (await client.post(f'/workouts/{control_id}/finish')).status_code == 200

    if change == 'reordered':
        response = await client.put(f'/bands/sets/{sid}/order', json=dict(band_ids=[strong,weak],expected_revision=1))
    else:
        response = await client.put(f'/bands/availability/{gym}/{sid}', json=dict(default_bring=False,expected_revision=1))
    assert response.status_code == 200, response.text
    next_id, current = await ordinary_add()

    def conservative(row):
        got = row['prescription']['sets'][0]
        if change == 'reordered':
            assert got['reason_code'] == 'no_available_step'
            assert got['target'] == target  # Original physical band/assignment, no retrospective rewrite.
        else:
            assert got['target'] is None  # No basis may be borrowed from absent equipment.

    conservative(current)
    assert (await client.post(f'/workouts/{next_id}/finish')).status_code == 200
    # A new client's no_basis is enriched under the changed current context too.
    payload = dict(client_uuid=str(uuid4()), source='free', status='active',gym_profile_id=gym,
        started_at=datetime.now(timezone.utc).isoformat(),exercises=[dict(client_uuid=str(uuid4()),exercise_id=fresh_exercise.id,
        order_index=0,prescription=deepcopy(first['prescription']),sets=[])])
    response = await client.post('/sync/workouts', json=payload)
    assert response.status_code == 200, response.text
    conservative(response.json()['workout']['exercises'][0])
    # Persisted fact retains original order identity and result after mutation.
    response = await client.get(f'/workouts/{wid}')
    saved = response.json()['exercises'][0]['sets'][0]['performance_snapshot']
    assert saved['target'] == target
    assert saved['result']['actual_reps'] == 12
