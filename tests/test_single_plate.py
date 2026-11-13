from types import SimpleNamespace
from api.services.exercise_tracking.equipment import available_loads
from api.schemas.tracking_configuration import validate_configuration
from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
import pytest
from api.services.single_plate import single_plate_weights, round_single_plate_weight

PLATES = [{'weight':2.5,'count':4,'unit':'kg'}, {'weight':5,'count':1,'unit':'kg'}, {'weight':10,'count':0,'unit':'kg'}]

def test_single_plate_rounding_and_mixed_units_preserve_actual_stock():
    assert single_plate_weights([{'weight':10,'count':1,'unit':'lb'}, {'weight':4.5359237,'count':2,'unit':'kg'}]) == (4.5359237,)
    assert round_single_plate_weight(7.5,PLATES)==5
    assert round_single_plate_weight(4,PLATES,prefer_down=True)==2.5
    assert round_single_plate_weight(1,PLATES,prefer_down=True) is None

def test_single_plate_denominations_never_sums_pairs_or_unavailable():
    for basis, modes, mode in [('total',['external_weight'],'external_weight'), ('plates_only',['external_weight'],'external_weight'), ('body_components',['bodyweight','added_weight'],'added_weight')]:
        loads=available_loads({'weight_basis':basis,'allowed_modes':modes},{'plates':PLATES,'loading_sides':2,'plate_loading':'single'})
        assert [(l.mode,l.weight_kg) for l in loads] == [(mode,2.5),(mode,5)]
    assert available_loads({'weight_basis':'plates_only','allowed_modes':['external_weight']},{'plate_loading':'single'}) == ()

def test_single_plate_configuration_validates_and_restores_without_migration():
    previous={'equipment':{'context':{'physical_key':'portable:plate:total:1'},'inventory':{'plate_loading':'single'}}}
    assert validate_configuration(previous)['equipment']['inventory']['plate_loading']=='single'
    exercise=SimpleNamespace(tracking_profile={'metric':'reps','weight_basis':'total','allowed_modes':['external_weight'],'equipment_requirements':['plate']})
    gym=SimpleNamespace(id=None,discs=PLATES)
    actual=assemble_tracking_defaults(exercise,gym,previous=previous)
    assert actual['equipment']['inventory']['plate_loading']=='single'
    assert [l['weight_kg'] for l in actual['equipment']['loads']]==[2.5,5]

def test_metric_progression_rejects_stale_sum_targets():
    import json
    from pathlib import Path
    from api.services.progression.metric_types import MetricContext
    from api.services.progression.metric_engine import plan_metric_positions
    ctx=json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text(encoding='utf-8'))['progression'][0]['context']
    ctx['profile'].update(weight_basis='total',allowed_modes=['external_weight'])
    target=ctx['history'][0]['snapshot']['target']
    target['load']={'mode':'external_weight','weight_kg':7.5}
    ctx['equipment'].update(loads=[target['load']],inventory={'plates':PLATES,'plate_loading':'single'})
    ctx['retained_targets']={'1':target};ctx['history']=[]
    assert plan_metric_positions(MetricContext.model_validate(ctx)).sets[0].target is None

@pytest.mark.asyncio
@pytest.mark.parametrize('reason,target,expected',[('progressed',7.5,5),('repeated_miss',4,2.5),('pain_hold',4,2.5)])
async def test_classic_single_plate_uses_actual_context_stock(monkeypatch,reason,target,expected):
    from api.services import autoprogression
    from api.services.progression import repository,engine
    from api.services.progression.types import Prescription,SetPrescription
    from api.services.load_context import EffectiveLoadContext
    async def build(*args,**kwargs):return None
    monkeypatch.setattr(repository,'build_context',build)
    monkeypatch.setattr(engine,'plan_exercise',lambda *args,**kwargs:Prescription('double',(SetPrescription(1,target,8,12,2),),reason,''))
    load=EffectiveLoadContext(None,None,None,'plate_loaded',2.5,'kg',2,'plates_only',None,tuple(PLATES))
    ex=SimpleNamespace(prescription=None,exercise_id=1,tracking_defaults={'equipment':{'inventory':{'plate_loading':'single','plates':[{'weight':99,'count':9,'unit':'kg'}]}}})
    result=await autoprogression.compute_autoprogression(None,ex,1,None,{},load_context=load)
    assert result['target_weight']==expected

@pytest.mark.asyncio
async def test_stored_single_plate_preserves_readiness_cap(monkeypatch):
    from api.services import autoprogression
    from api.services.progression import repository
    from api.services.progression.types import Prescription,SetPrescription
    async def forbidden(*args,**kwargs):raise AssertionError('stored prescription must not be recomputed')
    monkeypatch.setattr(repository,'build_context',forbidden)
    stored=Prescription('double',(SetPrescription(1,4,8,12,2),),'readiness_limit','cap')
    ex=SimpleNamespace(prescription=stored.to_dict(),exercise_id=1,tracking_defaults={'equipment':{'inventory':{'plate_loading':'single','plates':PLATES}}})
    actual=await autoprogression.compute_autoprogression(None,ex,1,None,{})
    assert actual['target_weight']==2.5
    assert actual['reason_code']=='readiness_limit'
