from copy import deepcopy
from uuid import uuid4
import pytest
from sqlalchemy import select

pytestmark = pytest.mark.asyncio


def payload():
    return {'id': str(uuid4()), 'name': 'Travel bands', 'ownership': 'personal', 'expected_revision': 0, 'bands': [
        {'id': str(uuid4()), 'label': 'light', 'position': 0, 'nominal_min_kg': 0},
        {'id': str(uuid4()), 'label': 'heavy', 'position': 1}]}


async def test_reorder_and_replacement_keep_identity(client, db):
    from api.services.models import BandSetOrderVersion
    p = payload()
    url = f"/bands/sets/{p['id']}"
    created = await client.put(url, json=p)
    assert created.status_code == 200, created.text
    original = created.json()['bands'][0]
    assert (await client.put(url, json=p)).json()['revision'] == 1
    p['expected_revision'] = 1
    p['bands'][0]['label'] = 'renamed'
    renamed = (await client.put(url, json=p)).json()['bands'][0]
    p['expected_revision'] = 2
    p['bands'].reverse()
    for i, b in enumerate(p['bands']): b['position'] = i
    reordered = (await client.put(url, json=p)).json()
    assert reordered['order_revision'] == 2
    old = await db.scalar(select(BandSetOrderVersion).where(BandSetOrderVersion.set_id == p['id'], BandSetOrderVersion.order_revision == 1))
    assert old.band_ids == [original['id'], created.json()['bands'][1]['id']]
    p['expected_revision'] = 3
    p['bands'][1]['id'] = str(uuid4())
    replacement = (await client.put(url, json=p)).json()['bands'][1]
    assert renamed['id'] == original['id'] and replacement['id'] != original['id']
    stale = deepcopy(p); stale['bands'][0]['label'] = 'stale'
    conflict = await client.put(url, json=stale)
    assert conflict.status_code == 409 and conflict.json()['detail']['revision'] == 4


async def test_band_write_identity_and_history(client, db, test_user, seeded_history, monkeypatch):
    from tests.test_tracking_writes import sample
    from tests.integration.test_machine_mode_sync import snapshot
    from api.services.models import AppUser, GymProfile
    from api.schemas.bands import BandSetPayload
    from api.services.bands import put_band_set
    monkeypatch.setenv('P111_TRACKING_ENABLED', 'true')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', 'true')
    p = payload()
    assert (await client.put(f"/bands/sets/{p['id']}", json=p)).status_code == 200
    gym = GymProfile(id=uuid4(), app_user_id=test_user.id, name='band workout')
    db.add(gym); await db.commit()
    value = sample()
    value['equipment_context']['gym_profile_id'] = str(gym.id)
    value['profile'].update(load_family='band_resistance', allowed_modes=['band_resistance'], weight_basis='none')
    band = dict(set_id=p['id'], band_id=p['bands'][0]['id'], order_revision=1, position=0, label='light', nominal_min_kg=0)
    value['target']['load'] = value['result']['load'] = {'mode': 'band_resistance', 'band': band}
    body = snapshot(seeded_history.id, sets=[{'client_uuid': str(uuid4()), 'set_number': 1, 'performance_snapshot': value, 'expected_performance_revision': 0}])
    body['band_availability_overrides'] = {p['id']: True}
    created = await client.post('/sync/workouts', json=body)
    assert created.status_code == 200, created.text
    assert created.json()['workout']['band_availability_overrides'] == {p['id']: True}
    row = created.json()['workout']['exercises'][0]['sets'][0]
    assert row['weight'] is None and row['reps'] is None and row['analytics_load_snapshot'] is None
    archived = await client.request('DELETE', f"/bands/sets/{p['id']}", json={'expected_revision': 1})
    assert archived.status_code == 200
    assert (await client.post('/sync/workouts', json=body)).status_code == 200
    value['result']['goal_met'] = False
    updated = await client.patch(f"/workout-session-sets/{row['id']}", json={'performance_snapshot': value, 'expected_performance_revision': 1})
    assert updated.status_code == 200, updated.text
    stranger = AppUser(firebase_uid=str(uuid4()), email=f'{uuid4()}@example.invalid')
    db.add(stranger); await db.commit()
    foreign = payload()
    await put_band_set(db, stranger.id, BandSetPayload(**foreign), 0)
    value['result']['load']['band'] = dict(band, set_id=foreign['id'], band_id=foreign['bands'][0]['id'])
    for enabled in ('true', 'false'):
        monkeypatch.setenv('P111_TRACKING_ENABLED', enabled)
        denied = await client.patch(f"/workout-session-sets/{row['id']}", json={'performance_snapshot': value, 'expected_performance_revision': 2})
        assert denied.status_code == 404, denied.text
        monkeypatch.setenv('P111_ACCEPT_TRACKING_V1', enabled)
        foreign_sync = deepcopy(body)
        foreign_sync['exercises'][0]['sets'][0].update(performance_snapshot=value, expected_performance_revision=2)
        denied_sync = await client.post('/sync/workouts', json=foreign_sync)
        assert denied_sync.status_code == 404, denied_sync.text
    await db.delete(stranger); await db.commit()


async def test_owner_and_availability(client, db, test_user):
    from api.services.models import GymProfile, AppUser
    p = payload()
    await client.put(f"/bands/sets/{p['id']}", json=p)
    gym = GymProfile(id=uuid4(), app_user_id=test_user.id, name='here')
    stranger = AppUser(firebase_uid=str(uuid4()), email=f'{uuid4()}@example.invalid')
    db.add_all([gym, stranger]); await db.commit()
    foreign = GymProfile(id=uuid4(), app_user_id=stranger.id, name='there')
    db.add(foreign); await db.commit()
    url = f"/bands/availability/{gym.id}/{p['id']}"
    assert (await client.put(url, json={'default_bring': True, 'expected_revision': 0})).status_code == 200
    assert (await client.get(url)).json()['default_bring'] is True
    assert (await client.put(f"/bands/availability/{foreign.id}/{p['id']}", json={'default_bring': True, 'expected_revision': 0})).status_code == 404
    bad = deepcopy(p); bad['id'] = str(uuid4())
    assert (await client.put(f"/bands/sets/{bad['id']}", json=bad)).status_code == 404
    await db.delete(stranger); await db.commit()


async def test_reorder_is_complete_and_historical_positions_validate(client, db, test_user):
    from api.services.bands import validate_band_snapshot
    from api.schemas.exercise_tracking import BandSnapshot
    from fastapi import HTTPException
    p = payload()
    url = f"/bands/sets/{p['id']}"
    await client.put(url, json=p)
    order_url = url + '/order'
    bad = await client.put(order_url, json={'band_ids': [p['bands'][0]['id']], 'expected_revision': 1})
    assert bad.status_code == 422
    order = [p['bands'][1]['id'], p['bands'][0]['id']]
    changed = await client.put(order_url, json={'band_ids': order, 'expected_revision': 1})
    assert changed.status_code == 200 and changed.json()['order_revision'] == 2
    assert (await client.put(order_url, json={'band_ids': order, 'expected_revision': 1})).json()['revision'] == 2
    old = BandSnapshot(set_id=p['id'], band_id=p['bands'][0]['id'], order_revision=1, position=0, label='light')
    await validate_band_snapshot(db, test_user.id, old)
    with pytest.raises(HTTPException) as exc:
        await validate_band_snapshot(db, test_user.id, old.model_copy(update={'order_revision': 2}))
    assert exc.value.status_code == 409
    assert exc.value.detail['revision'] == 2 and exc.value.detail['order_revision'] == 2
    other = payload()
    await client.put(f"/bands/sets/{other['id']}", json=other)
    mixed = dict(p, expected_revision=2, bands=[dict(p['bands'][0], id=other['bands'][0]['id']), p['bands'][1]])
    assert (await client.put(url, json=mixed)).status_code == 404


async def test_band_migration_in_isolated_schema(db):
    import importlib.util
    from pathlib import Path
    from sqlalchemy import text
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    schema = 'band_migration_' + uuid4().hex
    connection = await db.connection()
    try:
        await connection.execute(text(f'CREATE SCHEMA {schema}'))
        await connection.execute(text(f'SET LOCAL search_path TO {schema}'))
        await connection.execute(text('CREATE TABLE app_users (id BIGINT PRIMARY KEY)'))
        await connection.execute(text('CREATE TABLE gym_profiles (id UUID PRIMARY KEY)'))
        await connection.execute(text('CREATE TABLE workout_sessions (id BIGINT PRIMARY KEY)'))
        path = Path(__file__).parents[2] / 'migrations/versions/20261031_02_band_library.py'
        spec = importlib.util.spec_from_file_location('band_migration', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        def run(sync_connection, method):
            with Operations.context(MigrationContext.configure(sync_connection)):
                method()
        await connection.run_sync(lambda c: run(c, migration.upgrade))
        tables = (await connection.execute(text('SELECT table_name FROM information_schema.tables WHERE table_schema=:s'), {'s': schema})).scalars().all()
        assert {'band_sets', 'bands', 'band_set_order_versions', 'band_availability_defaults'} <= set(tables)
        name_column = (await connection.execute(text("SELECT is_nullable, character_maximum_length FROM information_schema.columns WHERE table_schema=:s AND table_name='band_sets' AND column_name='name'"), {'s': schema})).one()
        assert tuple(name_column) == ('NO', 120)
        await connection.execute(text('INSERT INTO app_users VALUES (1)'))
        await connection.execute(text("INSERT INTO band_sets(id, app_user_id, name, ownership, revision, order_revision) VALUES (:id,1,'Travel bands','personal',1,1)"), {'id': uuid4()})
        assert (await connection.execute(text('SELECT name FROM band_sets'))).scalar_one() == 'Travel bands'
        with pytest.raises(RuntimeError, match='history present'):
            await connection.run_sync(lambda c: run(c, migration.downgrade))
        await connection.execute(text('DELETE FROM band_sets'))
        await connection.run_sync(lambda c: run(c, migration.downgrade))
    finally:
        await db.rollback()


async def test_session_availability_does_not_leak_to_other_workout(client, seeded_history, monkeypatch):
    from tests.integration.test_machine_mode_sync import snapshot
    p = payload()
    await client.put(f"/bands/sets/{p['id']}", json=p)
    first = snapshot(seeded_history.id)
    first['band_availability_overrides'] = {p['id']: True}
    one = await client.post('/sync/workouts', json=first)
    assert one.status_code == 200, one.text
    other = await client.post('/sync/workouts', json=snapshot(seeded_history.id))
    assert other.status_code == 200 and other.json()['workout']['band_availability_overrides'] == {}
    first.pop('band_availability_overrides')
    preserved = await client.post('/sync/workouts', json=first)
    assert preserved.status_code == 200 and preserved.json()['workout']['band_availability_overrides'] == {p['id']: True}



async def test_set_name_create_read_rename_and_retry_preserve_identity(client, db):
    from api.services.models import BandSet, BandSetOrderVersion
    p = payload()
    url = f"/bands/sets/{p['id']}"
    created = await client.put(url, json=p)
    assert created.status_code == 200, created.text
    initial = created.json()
    assert initial['name'] == 'Travel bands'
    assert (await client.get(url)).json()['name'] == 'Travel bands'
    assert next(s for s in (await client.get('/bands/sets')).json() if s['id'] == p['id'])['name'] == 'Travel bands'
    p.update(name='Home bands', expected_revision=1)
    changed = await client.put(url, json=p)
    assert changed.status_code == 200, changed.text
    renamed = changed.json()
    assert renamed['name'] == 'Home bands' and renamed['revision'] == 2
    assert renamed['id'] == initial['id'] and renamed['bands'] == initial['bands']
    assert renamed['order_revision'] == initial['order_revision'] == 1
    assert (await client.put(url, json=p)).json() == renamed
    stale = await client.put(url, json=dict(p, name='Travel bands'))
    assert stale.status_code == 409 and stale.json()['detail']['revision'] == 2
    row = await db.get(BandSet, p['id'])
    assert row.name == 'Home bands'
    orders = (await db.scalars(select(BandSetOrderVersion).where(BandSetOrderVersion.set_id == p['id']))).all()
    assert len(orders) == 1 and orders[0].band_ids == [b['id'] for b in initial['bands']]
    for name in ('', '   ', 'x' * 121, None):
        invalid = dict(p, name=name, expected_revision=2)
        assert (await client.put(url, json=invalid)).status_code == 422
    invalid = dict(p); invalid.pop('name')
    assert (await client.put(url, json=invalid)).status_code == 422
    assert (await client.get(url)).json() == renamed
