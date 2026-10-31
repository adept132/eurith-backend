from api.services.exercise_tracking.equipment import tracking_eligibility, available_loads
from api.services.gym_selection import eligible_for_gym
from api.schemas.gym_profiles import GymProfilePayload
from api.services.gym_profiles import _payload_values


def profile(requirements=None, **changes):
    return dict(metric='steps', weight_basis='per_implement', implement_count=2,
                allowed_modes=['external_weight'], equipment_requirements=requirements or
                {'all_of': [{'any_of': [{'code': 'dumbbell', 'count': 2}, {'code': 'kettlebell', 'count': 2}]}]}, **changes)


def test_pair_and_unknown_equipment():
    one_dumbbell = tracking_eligibility(profile(), {'equipment': ['dumbbell'], 'equipment_counts': {'dumbbell': 1}}, [], [])
    two_dumbbells = tracking_eligibility(profile(), {'equipment_counts': {'dumbbell': 2}}, [], [])
    assert not one_dumbbell.allowed and two_dumbbells.allowed
    assert tracking_eligibility(profile(), {'equipment_counts': {'kettlebell': 2}}, [], []).allowed
    assert not tracking_eligibility(profile(['unknown']), {'equipment': ['unknown']}, [], []).allowed
    required = profile(['bench', 'barbell'])
    assert not tracking_eligibility(required, {'equipment': ['bench']}, [], []).allowed
    assert tracking_eligibility(required, {'equipment': ['bench', 'barbell']}, [], []).allowed


def test_specialized_equipment_is_not_legacy_gym():
    for code in ('sled', 'assisted_machine'):
        assert not tracking_eligibility(profile([code]), None, [], []).allowed
        assert not tracking_eligibility(profile([code]), {'equipment': ['block_machine']}, [], []).allowed
    assert not eligible_for_gym({'tracking_profile': profile(), 'equipment_needed': ['dumbbell']}, {'equipment_counts': {'dumbbell': 1}}, [], ()).eligible


def test_available_loads_are_physical():
    context = {'implements': [{'code': 'dumbbell', 'weight': w, 'count': c, 'unit': 'kg'} for w,c in [(24,2),(26,1),(28,2)]]}
    assert [x.weight_kg for x in available_loads(profile(), context)] == [24,28]
    assert available_loads(profile(), {'steps': [{'category': 'dumbbell', 'value': 2, 'unit': 'kg'}]}) == ()
    assert [x.assistance_kg for x in available_loads(dict(profile(['assisted_machine']), allowed_modes=['assistance_kg'], weight_basis='body_components'), {'load_values': [10,20,30], 'step_unit': 'kg'})] == [10,20,30]
    assert [x.weight_kg for x in available_loads(dict(profile(['sled']), weight_basis='plates_only'), {'discs': [{'weight': 10, 'count': 2, 'unit': 'kg'}]})] == [0,10,20]


def test_old_put_omission_preserves_inventory():
    old = GymProfilePayload(name='Old', expected_revision=1)
    assert 'implements' not in _payload_values(old) and 'equipment_counts' not in _payload_values(old)
    new = GymProfilePayload(name='New', expected_revision=1, implements=[{'code':'dumbbell','weight':24,'count':2,'unit':'kg'}], equipment_counts={'dumbbell':2})
    assert _payload_values(new)['implements'][0]['count'] == 2


def test_reviewed_carries_have_complete_alternative_kits():
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    for entry in load_tracking_catalog():
        if entry.catalog_key in ('farmer_carry', 'suitcase_carry'):
            count = entry.profile.implement_count
            assert not tracking_eligibility(entry.profile, {'equipment_counts':{'dumbbell':count-1}}, [], []).allowed
            assert tracking_eligibility(entry.profile, {'equipment_counts':{'kettlebell':count}}, [], []).allowed

def test_shared_equipment_fixtures():
    import json
    from pathlib import Path
    for case in json.loads((Path(__file__).parent/'fixtures/p111_equipment_golden.json').read_text()):
        assert tracking_eligibility(case['profile'], case['gym'], [], []).allowed == case['allowed']
        if 'loads' in case:
            assert [load.weight_kg for load in available_loads(case['profile'], case['context'])] == case['loads']

def test_machine_category_needs_available_setup_and_band_needs_physical_member():
    assert not tracking_eligibility(profile(['block_machine']), {'equipment':['block_machine'],'id':'gym'}, [], []).allowed
    assert tracking_eligibility(profile(['block_machine']), {'id':'gym'}, [{'gym_id':'gym','is_available':True,'load_mode':'stack'}], []).allowed
    assert not tracking_eligibility(profile(['band']), {'equipment':['band']}, [], []).allowed
    assert tracking_eligibility(profile(['band']), {}, [], [{'bands':[{'id':'b'}]}]).allowed

def test_duplicate_stock_rows_combine_only_matching_weights():
    stocks=[{'code':'dumbbell','weight':24,'count':1,'unit':'kg'}]*2
    assert [x.weight_kg for x in available_loads(profile(), {'implements':stocks})] == [24]


def test_added_loads_only_explicit_supported_finite_stock():
    body=dict(weight_basis='body_components',allowed_modes=['bodyweight','added_weight'])
    stock={'added_loads':[{'weight':10,'unit':'lb'},{'weight':4.5359237,'unit':'kg'},{'weight':5,'unit':'kg'},{'weight':float('nan'),'unit':'kg'},{'weight':-1,'unit':'kg'}]}
    assert [load.weight_kg for load in available_loads(body,stock)]==[4.5359237,5]
    assert available_loads(body,{'discs':[{'weight':5,'count':2,'unit':'kg'}]})==()
    assert available_loads(dict(body,allowed_modes=['assistance_kg']),stock)==()


def test_body_components_physical_key_matches_mobile_nullable_count():
    from types import SimpleNamespace
    from api.services.exercise_catalog_tracking import load_tracking_catalog
    from api.services.exercise_tracking.current_equipment import assemble_tracking_defaults
    profile = next(c.profile.model_dump(mode='json') for c in load_tracking_catalog() if c.catalog_key == 'pullup')
    assert profile['implement_count'] is None
    defaults = assemble_tracking_defaults(SimpleNamespace(tracking_profile=profile))
    assert defaults['equipment']['context']['physical_key'] == 'portable:pullup_bar:body_components:1'
