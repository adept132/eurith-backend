import uuid
from types import SimpleNamespace as NS
from datetime import date
from unittest.mock import AsyncMock
import pytest
from api.routers import plans
from api.schemas.plan import GenerationComparison
from api.services.models import Exercise
from tests.test_select_exercises import ex

@pytest.mark.asyncio
@pytest.mark.parametrize('added', [[], [{'weight':5,'unit':'kg'}]])
async def test_custom_bodyweight_current_assembly_keeps_both_numeric_modes(client, db, test_user, fresh_exercise, added):
    from api.services.models import GymProfile, GymExerciseSetup
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
    profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.catalog_key=='pullup')
    # Exact mode/basis/count choice emitted by the production custom bodyweight editor.
    profile.update(allowed_modes=['bodyweight','added_weight','assistance_kg','band_assistance'],source='user_confirmed',implement_count=None,equipment_requirements=['assisted_machine'])
    fresh_exercise.tracking_profile=profile;await db.commit()
    gym_id,setup_id=uuid.uuid4(),uuid.uuid4()
    assert (await client.put(f'/gym-profiles/{gym_id}',json=dict(name='Own assistance',equipment=['assisted_machine'],expected_revision=0))).status_code==200
    setup=await client.put(f'/gym-profiles/{gym_id}/exercise-setups/user/{fresh_exercise.id}/stack',json=dict(id=str(setup_id),is_available=True,is_preferred=True,step_value=5,step_unit='kg',loading_sides=1,weight_basis='displayed',expected_revision=0,load_values=[10,20,30]))
    assert setup.status_code==200,setup.text
    preference=await client.put(f'/gym-profiles/{gym_id}/equipment-preferences/user/{fresh_exercise.id}',json=dict(id=str(uuid.uuid4()),context_key=f'p111-added:setup:{setup_id}',selected_bar=None,selected_collar_id=None,expected_revision=0,added_loads=added))
    assert preference.status_code==200,preference.text
    db.expire_all();await db.refresh(fresh_exercise)
    defaults=await assemble_current_tracking_defaults(db,fresh_exercise,await db.get(GymProfile,gym_id),setup=await db.get(GymExerciseSetup,setup_id))
    assert [l['assistance_kg'] for l in defaults['equipment']['loads'] if l['mode']=='assistance_kg']==[10,20,30]
    assert [l['weight_kg'] for l in defaults['equipment']['loads'] if l['mode']=='added_weight']==[x['weight'] for x in added]

@pytest.mark.asyncio
async def test_all_automatic_paths_obey_tracking_gate(client, db, test_user, monkeypatch):
    legacy = Exercise(name='gate-reps', main_muscle_group='Грудь', fatigue_tier=2, difficulty='beginner', category='Изолирующее', equipment_needed=[], secondary_muscle_groups=[], source='custom', app_user_id=test_user.id)
    hold = Exercise(name='gate-seconds', main_muscle_group='Грудь', fatigue_tier=3, difficulty='beginner', category='Изолирующее', equipment_needed=[], secondary_muscle_groups=[], source='custom', app_user_id=test_user.id)
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    hold.tracking_profile = next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.profile.metric == 'seconds')
    hold.tracking_profile['equipment_requirements'] = []
    db.add_all([legacy,hold]); await db.commit(); await db.refresh(legacy); await db.refresh(hold)
    profile=NS(experience_level='intermediate', settings={}, volume_budget={})
    day=NS(name='Push',template_type='push',muscle_targets=[1])
    blueprint=NS(id=uuid.uuid4(),name='Split',length_days=1,slots=[NS(day_order=1,day=day)])
    monkeypatch.setattr(plans,'_load_generation_context',AsyncMock(return_value=(profile,blueprint,[legacy,hold],None)))
    monkeypatch.setattr(plans,'_load_commands_context',AsyncMock(return_value=(profile,[legacy,hold])))
    monkeypatch.setattr(plans.VolumeService,'calculate_session_targets',AsyncMock(return_value={'chest':{'target_sets':4}}))
    monkeypatch.setattr(plans,'_generation_comparison',AsyncMock(return_value=GenerationComparison(applied_from=date.today(),mode='full')))
    generated=await client.post('/plans/generate',json={'config':{'seed':18}})
    assert generated.status_code==200, generated.text
    data=generated.json()
    assert data['inputs']['allowed_tracking_metrics']==['reps']
    assert all(e['exercise_id']==legacy.id for d in data['days'] for e in d['exercises'])
    forged=data['days'][0]
    forged['exercises']=[dict(forged['exercises'][0],exercise_id=hold.id,name=hold.name)]
    preview=await client.post('/plans/generate/preview',json={'days':[forged]})
    assert preview.status_code==400, preview.text
    commands=await client.post('/plans/commands/apply',json={'base_draft':forged,'command_log':[]})
    assert commands.status_code==200,commands.text
    assert not commands.json()['final_draft']['exercises']
    confirm=await client.post('/plans/generate/confirm',json={'days':[forged]})
    assert confirm.status_code==400,confirm.text
    enabled=await client.post('/plans/generate',json={'config':{'allowed_tracking_metrics':['seconds']}})
    assert enabled.status_code==200,enabled.text
    assert enabled.json()['days'][0]['exercises'][0]['exercise_id']==hold.id
    assert enabled.json()['days'][0]['exercises'][0]['tracking_prescription']['equipment']['context']['physical_key']
    preset=await client.post('/plans/generate/presets',json={'name':'Metrics','settings':{'allowed_tracking_metrics':['reps','seconds']}})
    assert preset.status_code==201,preset.text
    assert preset.json()['settings']['allowed_tracking_metrics']==['reps','seconds']
    # Saved explicit replacements and automatic replacements get the same pool.
    profile.settings={'generator_rules':[{'id':'disabled','scope':'all','enabled':True,'command':{
        'type':'REPLACE_EXERCISE','params':{'from_exercise_id':legacy.id,'to':{'exercise_id':hold.id,'name':hold.name}},'seed':18}}]}
    again=await client.post('/plans/generate',json={'config':{'seed':18}})
    assert again.status_code==200,again.text
    assert all(e['exercise_id']==legacy.id for d in again.json()['days'] for e in d['exercises'])
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    confirmed=await client.post('/plans/generate/confirm',json={'days':enabled.json()['days'],'config':{'allowed_tracking_metrics':['seconds']}})
    assert confirmed.status_code==200,confirmed.text
    plan_id=confirmed.json()['created_plan_ids'][0]
    from api.services.models import WorkoutPlan, WorkoutPlanExercise
    from sqlalchemy import select
    plan=await db.get(WorkoutPlan,plan_id)
    assert plan.gym_snapshot['generator_config']['allowed_tracking_metrics']==['seconds']
    item=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan_id))
    assert item.tracking_prescription['retained_targets']=={}
    await db.commit()
    started=await client.post('/workouts/start',json={'source':'free','plan_id':plan_id})
    assert started.status_code==200,started.text
    detail=(await client.get(f"/workouts/{started.json()['id']}")).json()
    assert all(row['target'] is None for row in detail['exercises'][0]['prescription']['sets'])




@pytest.mark.asyncio
async def test_assistance_scale_api_roundtrip(client, db, test_user, fresh_exercise):
    from api.services.models import GymProfile
    gym=GymProfile(id=uuid.uuid4(),app_user_id=test_user.id,name='Own assistance',equipment=['assisted_machine'],bars=[],discs=[],steps=[])
    db.add(gym);await db.commit()
    path=f'/gym-profiles/{gym.id}/exercise-setups/user/{fresh_exercise.id}/stack'
    body={'id':str(uuid.uuid4()),'is_available':True,'is_preferred':True,'step_value':5,'step_unit':'lb','loading_sides':1,'weight_basis':'displayed','expected_revision':0,'load_values':[30,10,20,10]}
    response=await client.put(path,json=body)
    assert response.status_code==200,response.text
    assert response.json()['load_values']==[10,20,30]
    loaded=await client.get(f'/gym-profiles/{gym.id}/exercise-setups')
    assert loaded.json()[0]['load_values']==[10,20,30]
    edited=await client.put(path,json={**body,'expected_revision':1,'load_values':[10,40]})
    assert edited.status_code==200,edited.text
    omitted=await client.put(path,json={k:v for k,v in {**body,'expected_revision':2}.items() if k!='load_values'})
    assert omitted.status_code==200,omitted.text
    assert omitted.json()['load_values']==[10,40]
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.models import GymExerciseSetup
    from api.services.progression.metric_repository import build_metric_context
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    from fastapi import HTTPException
    fresh_exercise.tracking_profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if 'assistance_kg' in c.profile.allowed_modes)
    fresh_exercise.equipment_needed=['assisted_machine']
    await db.commit()
    await db.refresh(fresh_exercise)
    gym2, decisions, contexts=await plans._named_gym_context(db,test_user.id,gym.id,[fresh_exercise])
    assert decisions[fresh_exercise.id].setup_id==uuid.UUID(body['id'])
    await db.rollback()
    setup=await db.get(GymExerciseSetup,uuid.UUID(body['id']))
    # Restore ORM values following transaction expiry before using them.
    await db.refresh(fresh_exercise);await db.refresh(gym)
    defaults=assemble_tracking_defaults(fresh_exercise,gym,setup=setup)
    assert [l['assistance_kg'] for l in defaults['equipment']['loads']]==[4.5359237,18.1436948]
    session=NS(exercise=fresh_exercise,exercise_id=fresh_exercise.id,tracking_defaults=defaults,target_sets=1,recommended_rir=2)
    ctx=await build_metric_context(db,session,test_user.id,{})
    assert [l.assistance_kg for l in ctx.equipment.loads]==[4.5359237,18.1436948]
    # A matching numeric exercise ID in a different source is not the same setup.
    actual_owner=fresh_exercise.app_user_id
    fresh_exercise.app_user_id=None
    with pytest.raises(HTTPException) as foreign:
        await build_metric_context(db,session,test_user.id,{})
    assert foreign.value.status_code==404
    fresh_exercise.app_user_id=actual_owner
    await db.rollback();await db.refresh(gym)
    clear=await client.put(path,json={**body,'expected_revision':2,'load_values':None})
    assert clear.status_code==200,clear.text
    assert clear.json()['load_values'] is None

@pytest.mark.asyncio
async def test_confirmed_carry_refreshes_current_pair_stock_at_start(client,db,test_user,fresh_exercise,monkeypatch):
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.models import GymProfile, WorkoutPlanExercise, WorkoutSessionExercise
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload
    from api.services.progression.metric_repository import build_metric_context
    fresh_exercise.tracking_profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.profile.weight_basis=='per_implement' and c.profile.implement_count==2)
    fresh_exercise.equipment_needed=['dumbbell'];fresh_exercise.main_muscle_group='Грудь'
    gym=GymProfile(id=uuid.uuid4(),app_user_id=test_user.id,name='Carry',equipment=['dumbbell'],bars=[],discs=[],steps=[],implements=[{'code':'dumbbell','weight':24,'count':2,'unit':'kg'},{'code':'dumbbell','weight':26,'count':1,'unit':'kg'}])
    db.add(gym);await db.commit();await db.refresh(fresh_exercise)
    profile=NS(experience_level='intermediate',settings={},volume_budget={})
    blueprint=NS(id=uuid.uuid4(),name='Split',length_days=1,slots=[NS(day_order=1,day=NS(name='Push',template_type='push',muscle_targets=[1]))])
    monkeypatch.setattr(plans,'_load_generation_context',AsyncMock(return_value=(profile,blueprint,[fresh_exercise],None)))
    monkeypatch.setattr(plans.VolumeService,'calculate_session_targets',AsyncMock(return_value={'chest':{'target_sets':2}}))
    monkeypatch.setattr(plans,'_generation_comparison',AsyncMock(return_value=GenerationComparison(applied_from=date.today(),mode='full')))
    config={'allowed_tracking_metrics':['steps']}
    result=await client.post('/plans/generate',json={'gym_profile_id':str(gym.id),'config':config})
    assert result.status_code==200,result.text
    days=result.json()['days'];defaults=days[0]['exercises'][0]['tracking_prescription']
    assert [v['weight_kg'] for v in defaults['equipment']['loads']]==[24]
    saved=await client.post('/plans/generate/confirm',json={'gym_profile_id':str(gym.id),'days':days,'config':config})
    assert saved.status_code==200,saved.text
    plan_id=saved.json()['created_plan_ids'][0]
    gym.implements=[{'code':'dumbbell','weight':28,'count':2,'unit':'kg'}];await db.commit()
    monkeypatch.setenv('P111_TRACKING_ENABLED','1')
    started=await client.post('/workouts/start',json={'source':'free','plan_id':plan_id})
    assert started.status_code==200,started.text
    item=await db.scalar(select(WorkoutSessionExercise).where(WorkoutSessionExercise.workout_session_id==started.json()['id']).options(selectinload(WorkoutSessionExercise.exercise)))
    ctx=await build_metric_context(db,item,test_user.id)
    assert [v.weight_kg for v in ctx.equipment.loads]==[28]
    template=await db.scalar(select(WorkoutPlanExercise).where(WorkoutPlanExercise.plan_id==plan_id))
    assert [v['weight_kg'] for v in template.tracking_prescription['equipment']['loads']]==[24]
    await db.commit()

@pytest.mark.asyncio
async def test_band_generation_resolves_owner_and_current_availability(client,db,test_user,fresh_exercise):
    from api.services.models import GymProfile
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.schemas.plan import GenerateConfig
    gym=GymProfile(id=uuid.uuid4(),app_user_id=test_user.id,name='Bands',equipment=[],bars=[],discs=[],steps=[])
    db.add(gym);await db.commit()
    fresh_exercise.tracking_profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.profile.load_family=='band_resistance')
    await db.commit()
    sid,bid=uuid.uuid4(),uuid.uuid4()
    created=await client.put('/bands/sets',json={'id':str(sid),'name':'Personal','ownership':'personal','expected_revision':0,'bands':[{'id':str(bid),'label':'Light','position':0}]})
    assert created.status_code==200,created.text
    pool,bands=await plans._tracking_generation_pool(db,test_user.id,[fresh_exercise],gym.id,GenerateConfig(),{})
    assert pool==[] and not bands
    changed=await client.put(f'/bands/availability/{gym.id}/{sid}',json={'default_bring':True,'expected_revision':0})
    assert changed.status_code==200,changed.text
    pool,bands=await plans._tracking_generation_pool(db,test_user.id,[fresh_exercise],gym.id,GenerateConfig(),{})
    assert pool==[fresh_exercise] and bands[0].id==sid
    defaults=plans._assemble_tracking_days
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    assert assemble_tracking_defaults(fresh_exercise,gym,bands)['equipment']['loads'][0]['band']['band_id']==str(bid)
    pool,bands=await plans._tracking_generation_pool(db,test_user.id,[fresh_exercise],gym.id,GenerateConfig(band_availability_overrides={sid:False}),{})
    assert pool==[]
    from fastapi import HTTPException
    with pytest.raises(HTTPException):
        await plans._tracking_generation_pool(db,test_user.id,[fresh_exercise],gym.id,GenerateConfig(band_availability_overrides={uuid.uuid4():True}),{})
    await db.commit()

def test_disabled_metrics_are_not_reported_as_missing_gym_equipment():
    from api.routers.plans import _gym_issues
    day=NS(day_tag='push',coverage={'chest':{'target':4,'filled':0}})
    assert _gym_issues([day],[NS(id=1,main_muscle_group='Грудь')],{})==[]

@pytest.mark.asyncio
@pytest.mark.parametrize('metric',['seconds','steps'])
async def test_manual_metric_off_preview_and_confirm(client,db,test_user,fresh_exercise,monkeypatch,metric):
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    fresh_exercise.tracking_profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.profile.metric==metric)
    fresh_exercise.tracking_profile={**fresh_exercise.tracking_profile,'equipment_requirements':[]}
    fresh_exercise.equipment_needed=[];await db.commit()
    profile=NS(experience_level='intermediate',settings={},volume_budget={})
    blueprint=NS(id=uuid.uuid4(),name='Split',length_days=1,slots=[])
    monkeypatch.setattr(plans,'_load_generation_context',AsyncMock(return_value=(profile,blueprint,[fresh_exercise],None)))
    monkeypatch.setattr(plans,'_generation_comparison',AsyncMock(return_value=GenerationComparison(applied_from=date.today(),mode='full')))
    day={'day_tag':'push','day_name':'Push','coverage':{},'exercises':[{'exercise_id':fresh_exercise.id,'name':fresh_exercise.name,'selection_origin':'manual','target_sets':2,'order_index':0,'fatigue_tier':2,'primary_muscle':fresh_exercise.main_muscle_group}]}
    # Simulate an old exercise's retained assignment accidentally arriving on a replacement.
    day['exercises'][0].update(tracking_exercise_id=fresh_exercise.id+10000,
        tracking_prescription={'range':{'minimum':10,'maximum':80,'increment':5},'retained_targets':{'1':{
            'assignment_id':str(uuid.uuid4()),'metric':metric,'value':30,'load':{'mode':'external_weight','weight_kg':10},'target_rir':2}}})
    preview=await client.post('/plans/generate/preview',json={'days':[day]})
    assert preview.status_code==200,preview.text
    replacement=preview.json()['days'][0]['exercises'][0]
    assert replacement['tracking_exercise_id']==fresh_exercise.id
    assert replacement['tracking_prescription']['retained_targets']=={}
    assert replacement['tracking_prescription']['range']['minimum']==20
    assert preview.json()['inputs']['allowed_tracking_metrics']==['reps']
    monkeypatch.setattr(plans,'_load_commands_context',AsyncMock(return_value=(profile,[fresh_exercise])))
    comment=await client.post('/plans/commands/apply',json={'base_draft':preview.json()['days'][0],'command_log':[]})
    assert comment.status_code==200,comment.text
    assert comment.json()['final_draft']['exercises'][0]['selection_origin']=='manual'
    confirmed=await client.post('/plans/generate/confirm',json={'days':preview.json()['days']})
    assert confirmed.status_code==200,confirmed.text
    fresh_exercise.tracking_profile={**fresh_exercise.tracking_profile,'equipment_requirements':['sled']};await db.commit()
    unavailable=await client.post('/plans/generate/preview',json={'days':[day]})
    assert unavailable.status_code==400,unavailable.text

@pytest.mark.asyncio
async def test_portable_band_current_session_overrides_without_gym(client,db,test_user,fresh_exercise):
    from copy import deepcopy
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.bands import list_band_sets
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    from api.services.progression.metric_repository import build_metric_context
    from api.services.models import WorkoutSession
    fresh_exercise.tracking_profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.profile.load_family=='band_resistance')
    await db.commit()
    sid,bid=uuid.uuid4(),uuid.uuid4()
    created=await client.put('/bands/sets',json={'id':str(sid),'name':'Portable','ownership':'personal','expected_revision':0,'bands':[{'id':str(bid),'label':'Light','position':0}]})
    assert created.status_code==200,created.text
    defaults=assemble_tracking_defaults(fresh_exercise,None,await list_band_sets(db,test_user.id))
    saved=deepcopy(defaults)
    started=await client.post('/workouts/start',json={'source':'free'})
    assert started.status_code==200,started.text
    session=await db.get(WorkoutSession,started.json()['id'])
    item=NS(exercise=fresh_exercise,exercise_id=fresh_exercise.id,tracking_defaults=defaults,target_sets=1,recommended_rir=2,workout_session_id=session.id)
    session.band_availability_overrides={str(sid):False};await db.commit()
    ctx=await build_metric_context(db,item,test_user.id,{})
    assert not ctx.equipment.loads
    session.band_availability_overrides={str(sid):True};await db.commit()
    ctx=await build_metric_context(db,item,test_user.id,{})
    assert [l.band.band_id for l in ctx.equipment.loads]==[bid]
    assert defaults==saved
    await db.commit()


@pytest.mark.asyncio
async def test_confirmed_added_loads_api_assembly_dispatch(client, db, test_user, fresh_exercise):
    from api.services.models import GymProfile
    from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults, assemble_tracking_defaults
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.progression.metric_types import MetricContext
    from api.services.progression.dispatch import plan_tracking_exercise
    from api.services.bands import list_band_sets
    from tests.test_tracking_dispatch import legacy
    import json
    from pathlib import Path
    from copy import deepcopy
    gym_id=uuid.uuid4()
    response=await client.put(f'/gym-profiles/{gym_id}',json=dict(name='Confirmed additional loads',equipment=['pullup_bar'],expected_revision=0))
    assert response.status_code==200,response.text
    profile=next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.catalog_key=='pullup')
    fresh_exercise.tracking_profile=profile;await db.commit()
    gym=await db.get(GymProfile,gym_id)
    physical='portable:pullup_bar:body_components:1'  # Actual mobile editor key, including nullable count fallback.
    assert assemble_tracking_defaults(fresh_exercise,gym)['equipment']['context']['physical_key']==physical
    path=f'/gym-profiles/{gym_id}/equipment-preferences/user/{fresh_exercise.id}'
    payload=dict(id=str(uuid.uuid4()),context_key='p111-added:'+physical,selected_bar=None,selected_collar_id=None,expected_revision=0,
        added_loads=[{'weight':5,'unit':'kg'},{'weight':10,'unit':'kg'},{'weight':5,'unit':'kg'}])
    response=await client.put(path,json=payload)
    assert response.status_code==200,response.text
    assert response.json()['added_loads']==[{'weight':5.0,'unit':'kg'},{'weight':10.0,'unit':'kg'}]
    db.expire_all();gym=await db.get(GymProfile,gym_id);await db.refresh(fresh_exercise)
    band_set_id,band_id=uuid.uuid4(),uuid.uuid4()
    band_response=await client.put('/bands/sets',json=dict(id=str(band_set_id),name='Personal pullup band',ownership='personal',expected_revision=0,
        bands=[dict(id=str(band_id),label='Light',position=0)]))
    assert band_response.status_code==200,band_response.text
    bands=await list_band_sets(db,test_user.id)
    defaults=await assemble_current_tracking_defaults(db,fresh_exercise,gym,bands)
    band_load=next(load for load in defaults['equipment']['loads'] if load['mode']=='band_assistance')
    cases=json.loads((Path(__file__).parents[1]/'fixtures/p111_tracking_golden.json').read_text())['progression']
    for current,expected in [(band_load,{'mode':'bodyweight'}),({'mode':'bodyweight'},{'mode':'added_weight','weight_kg':5}),({'mode':'added_weight','weight_kg':5},{'mode':'added_weight','weight_kg':10})]:
        ctx=deepcopy(next(c['context'] for c in cases if c['name']=='bw_to_added'))
        ctx['profile']=profile;ctx['range']={'minimum':6,'maximum':12,'increment':1};ctx['equipment']=deepcopy(defaults['equipment'])
        ctx['equipment'].pop('inventory')
        ctx['orders']=[dict(set_id=str(band_set_id),revision=1,band_ids=[str(band_id)])]
        for fact in ctx['history']:
            fact['snapshot']['profile']=profile;fact['snapshot']['equipment_context']=defaults['equipment']['context']
            fact['snapshot']['target'].update(metric='reps',value=12,load=current)
            fact['snapshot']['result'].update(actual_reps=12,actual_seconds=None,load=current,goal_met=True)
        result=plan_tracking_exercise(legacy(),MetricContext.model_validate(ctx),None)
        assert result.sets[0].target.load.model_dump(mode='json',exclude_none=True)==expected
        assert result.sets[0].target.value==6
    # Personal bands and their history remain compatible at another place; added stock is current-place only.
    other_gym_id=uuid.uuid4()
    assert (await client.put(f'/gym-profiles/{other_gym_id}',json=dict(name='Other bar',equipment=['pullup_bar'],expected_revision=0))).status_code==200
    other_gym=await db.get(GymProfile,other_gym_id)
    elsewhere=await assemble_current_tracking_defaults(db,fresh_exercise,other_gym,bands)
    assert not any(load['mode']=='added_weight' for load in elsewhere['equipment']['loads'])
    ctx['equipment']=deepcopy(elsewhere['equipment']);ctx['equipment'].pop('inventory')
    for fact in ctx['history']:
        fact['snapshot']['target']['load']=band_load
        fact['snapshot']['result']['load']=band_load
    assert plan_tracking_exercise(legacy(),MetricContext.model_validate(ctx),None).sets[0].target.load.mode=='bodyweight'
    # Same profile is insufficient: a different exercise has no confirmed stock.
    other=NS(id=fresh_exercise.id+999,app_user_id=fresh_exercise.app_user_id,tracking_profile=profile)
    assert (await assemble_current_tracking_defaults(db,other,gym))['equipment']['loads']==[{'mode':'bodyweight'}]
    omitted=await client.put(path,json={k:v for k,v in dict(payload,expected_revision=1).items() if k!='added_loads'})
    assert omitted.status_code==200 and omitted.json()['added_loads']==response.json()['added_loads']
    cleared=await client.put(path,json=dict(payload,expected_revision=omitted.json()['revision'],added_loads=[]))
    assert cleared.status_code==200,cleared.text
    db.expire_all();gym=await db.get(GymProfile,gym_id);await db.refresh(fresh_exercise)
    assert (await assemble_current_tracking_defaults(db,fresh_exercise,gym))['equipment']['loads']==[{'mode':'bodyweight'}]
