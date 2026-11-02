from uuid import uuid4
import pytest
from sqlalchemy import select
from api.services.models import Exercise
from tests.test_tracking_writes import sample

pytestmark = pytest.mark.asyncio

@pytest.mark.parametrize('include_null', [False, True])
async def test_old_client_custom_creation_preserves_legacy_without_profile(client,db,monkeypatch,include_null):
    monkeypatch.setenv('P111_TRACKING_ENABLED','false')
    body=dict(name='Legacy no profile '+uuid4().hex,main_muscle_group='chest',client_uuid=str(uuid4()))
    if include_null:body['tracking_profile']=None
    response=await client.post('/exercises',json=body)
    assert response.status_code==201,response.text
    saved=await db.scalar(select(Exercise).where(Exercise.id==response.json()['id']))
    assert saved.tracking_profile is None
    assert saved.name==body['name'] and saved.client_uuid==body['client_uuid']

async def test_explicit_profile_creation_gate_strictness_and_replay(client,db,monkeypatch):
    body=dict(name='Confirmed profile '+uuid4().hex,main_muscle_group='chest',client_uuid=str(uuid4()),tracking_profile=sample()['profile'])
    monkeypatch.setenv('P111_TRACKING_ENABLED','false')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','false')
    blocked=await client.post('/exercises',json=body)
    assert blocked.status_code==409 and blocked.json()['detail']['error']=='tracking_disabled'
    assert (await client.post('/exercises',json={**body,'tracking_profile':{}})).status_code==422
    monkeypatch.setenv('P111_TRACKING_ENABLED','true')
    created=await client.post('/exercises',json=body)
    assert created.status_code==201,created.text
    saved=await db.scalar(select(Exercise).where(Exercise.id==created.json()['id']))
    assert saved.tracking_profile['metric']==body['tracking_profile']['metric']
    assert saved.tracking_profile['source']=='user_confirmed'
    monkeypatch.setenv('P111_TRACKING_ENABLED','false')
    replay=await client.post('/exercises',json=body)
    assert replay.status_code==201 and replay.json()['id']==created.json()['id']
async def test_unseen_offline_custom_profile_uuid_survives_creation_rollback(client,db,monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED','false')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','true')
    body=dict(name='Queued before disable '+uuid4().hex,main_muscle_group='chest',client_uuid=str(uuid4()),tracking_profile=sample()['profile'])
    response=await client.post('/exercises',json=body)
    assert response.status_code==201,response.text
    saved=await db.scalar(select(Exercise).where(Exercise.id==response.json()['id']))
    assert saved.client_uuid==body['client_uuid'] and saved.tracking_profile['source']=='user_confirmed'

async def test_direct_profile_without_offline_uuid_stays_creation_gated(client,monkeypatch):
    monkeypatch.setenv('P111_TRACKING_ENABLED','false')
    monkeypatch.setenv('P111_ACCEPT_TRACKING_V1','true')
    response=await client.post('/exercises',json=dict(name='Direct profile '+uuid4().hex,main_muscle_group='chest',tracking_profile=sample()['profile']))
    assert response.status_code==409 and response.json()['detail']['error']=='tracking_disabled'
