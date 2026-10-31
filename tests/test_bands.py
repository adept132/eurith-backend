from uuid import uuid4
import pytest
from pydantic import ValidationError


def test_personal_availability_precedence():
    from api.schemas.bands import BandSetView
    from api.services.bands import resolve_available_bands
    gym, personal, local = uuid4(), uuid4(), uuid4()
    sets = [BandSetView(id=personal, name='Travel', ownership='personal', revision=1, order_revision=1, bands=[]),
            BandSetView(id=local, name='Local', ownership='gym', gym_id=gym, revision=1, order_revision=1, bands=[])]
    assert [s.id for s in resolve_available_bands(sets, gym, {}, {})] == [local]
    assert [s.id for s in resolve_available_bands(sets, gym, {personal: True}, {personal: False})] == [local]
    assert [s.id for s in resolve_available_bands(sets, gym, {}, {personal: True, local: False})] == [personal]
    assert resolve_available_bands(sets, uuid4(), {}, {}) == ()


def test_nominal_kg_is_descriptive_only():
    from api.schemas.bands import BandView
    a = BandView(id=uuid4(), label='red', position=0, nominal_min_kg=0, nominal_max_kg=5)
    assert a.nominal_min_kg == 0
    for values in ({'nominal_min_kg': -1}, {'nominal_min_kg': 5, 'nominal_max_kg': 4}, {'nominal_min_kg': float('inf')}):
        with pytest.raises(ValidationError):
            BandView(id=uuid4(), label='red', position=0, **values)


def test_reorder_requires_complete_unique_positions():
    from api.schemas.bands import BandSetPayload
    b = {'id': str(uuid4()), 'label': 'red', 'position': 0}
    with pytest.raises(ValidationError):
        BandSetPayload(id=uuid4(), name='Travel', ownership='personal', bands=[b, b])


def test_identical_nominals_do_not_join_physical_sets():
    from tests.test_tracking_writes import sample
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    from api.services.exercise_tracking.compatibility import recommendation_key, recommendation_compatible
    from copy import deepcopy
    value = sample()
    value['profile'].update(load_family='band_resistance', allowed_modes=['band_resistance'], weight_basis='none')
    band = dict(set_id=str(uuid4()), band_id=str(uuid4()), order_revision=1, position=0,
                label='red', nominal_min_kg=0, nominal_max_kg=10)
    value['target']['load'] = value['result']['load'] = dict(mode='band_resistance', band=band)
    other = deepcopy(value)
    for load in (other['target']['load'], other['result']['load']):
        load['band'] = dict(band, set_id=str(uuid4()), band_id=str(uuid4()))
    left, right = TrackingSetSnapshot.model_validate(value), TrackingSetSnapshot.model_validate(other)
    assert recommendation_key(left) == recommendation_key(right)
    assert not recommendation_compatible(left, right, {})



def test_band_set_name_is_required_and_validated():
    from api.schemas.bands import BandSetPayload
    values = dict(id=uuid4(), ownership='personal', bands=[])
    with pytest.raises(ValidationError):
        BandSetPayload(**values)
    for name in ('', '   ', 'x' * 121, None):
        with pytest.raises(ValidationError):
            BandSetPayload(**values, name=name)
    assert BandSetPayload(**values, name='  Travel bands  ').name == 'Travel bands'
