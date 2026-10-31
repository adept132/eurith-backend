import json
from pathlib import Path
import pytest

GOLDEN = json.loads((Path(__file__).parent / 'fixtures/p111_tracking_golden.json').read_text())

def api():
    from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingValidationError
    from api.services.exercise_tracking.dose import resolve_dose, evaluate_goal
    return TrackingSetSnapshot, TrackingValidationError, resolve_dose, evaluate_goal

@pytest.mark.parametrize('name', GOLDEN['valid'])
def test_dose_sources(name):
    Snapshot, _, resolve, evaluate = api()
    case = GOLDEN['valid'][name]
    snapshot = Snapshot.model_validate(case['snapshot'])
    assert resolve(snapshot).model_dump() == case['dose']
    assert evaluate(snapshot).status == case['goal']
    if name == 'success_30': assert resolve(snapshot).value == 30

@pytest.mark.parametrize('case', GOLDEN['invalid'])
def test_invalid_contract(case):
    Snapshot, Error, _, _ = api()
    with pytest.raises(Error) as caught: Snapshot.model_validate(case['snapshot'])
    assert caught.value.code == case['code']
    assert caught.value.path
    if "path" in case: assert caught.value.path == case["path"]

def test_nonfinite():
    Snapshot, Error, _, _ = api()
    import copy
    case = copy.deepcopy(GOLDEN['valid']['success_30']['snapshot'])
    case['target']['value'] = float('nan')
    with pytest.raises(Error): Snapshot.model_validate(case)


def test_compatibility_identity_and_serialization():
    from api.schemas.exercise_tracking import TrackingLoad
    from api.services.exercise_tracking.compatibility import compare_tracking_load, recommendation_key
    from uuid import UUID
    Snapshot, _, _, _ = api()
    s = Snapshot.model_validate(GOLDEN['valid']['success_30']['snapshot'])
    assert recommendation_key(s) == '[1,"seconds","external","total",1,"dumbbell:total"]'
    bw = TrackingLoad(mode='bodyweight')
    assert compare_tracking_load(TrackingLoad(mode='added_weight',weight_kg=0),bw,{}) == 'equal'
    assert compare_tracking_load(TrackingLoad(mode='assistance_kg',assistance_kg=10),bw,{}) == 'easier'
    assert compare_tracking_load(TrackingLoad(mode='external_weight',weight_kg=10),bw,{}) == 'incomparable'
    sid = UUID('00000000-0000-4000-8000-000000000002')
    aid = UUID('00000000-0000-4000-8000-000000000003')
    bid = UUID('00000000-0000-4000-8000-000000000004')
    def load(bid,position,revision=1):
        return TrackingLoad(mode='band_assistance',band=dict(set_id=sid,band_id=bid,order_revision=revision,position=position,label='band'))
    a,b = load(aid,0),load(bid,1)
    orders = {(sid,1):(aid,bid)}
    assert compare_tracking_load(a,b,orders) == 'harder'
    assert compare_tracking_load(a,b,{}) == 'incomparable'
    assert compare_tracking_load(a,load(bid,0,2),orders) == 'incomparable'
    assert compare_tracking_load(a,load(aid,1,2),orders) == 'equal'
    assert compare_tracking_load(a,load(bid,0),orders) == 'incomparable'
    assert compare_tracking_load(a,b,{(sid,1):(aid,aid,bid)}) == 'incomparable'


def test_free_reps_and_no_result():
    import copy
    Snapshot, _, resolve, evaluate = api()
    s = copy.deepcopy(GOLDEN['valid']['reps_12_target_12']['snapshot'])
    s['target'] = None
    snapshot = Snapshot.model_validate(s)
    assert resolve(snapshot).value == 12
    assert evaluate(snapshot).status == 'unknown'


@pytest.mark.parametrize('case', GOLDEN['recommendation_compatibility'], ids=lambda c: c['name'])
def test_recommendation_compatible(case):
    from api.services.exercise_tracking.compatibility import recommendation_key, recommendation_compatible
    Snapshot, _, _, _ = api()
    left, right = Snapshot.model_validate(case['left']), Snapshot.model_validate(case['right'])
    assert (recommendation_key(left) == recommendation_key(right)) == case['same_key']
    from uuid import UUID
    orders = {}
    for key, identities in case.get('orders', {}).items():
        set_id, revision = key.rsplit(':', 1)
        orders[(UUID(set_id), int(revision))] = tuple(UUID(identity) for identity in identities)
    assert recommendation_compatible(left, right, orders) == case['compatible']
    assert recommendation_compatible(right, left, orders) == case['compatible']
