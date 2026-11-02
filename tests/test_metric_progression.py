import json
from pathlib import Path
import pytest

GOLDEN = json.loads((Path(__file__).parent / 'fixtures/p111_tracking_golden.json').read_text(encoding='utf-8'))['progression']

@pytest.mark.parametrize('case', GOLDEN, ids=lambda c: c['name'])
def test_position_success_and_two_misses(case):
    from api.services.progression.metric_types import MetricContext
    from api.services.progression.metric_engine import plan_metric_positions
    result = plan_metric_positions(MetricContext.model_validate(case['context']))
    got = result.sets[0]
    expected = case['expected']
    assert got.reason_code == expected['reason_code']
    assert got.misses == expected['misses']
    assert (got.target.value if got.target else None) == expected['value']
    if got.target:
        assert got.target.model_dump(mode='json', exclude_none=True) == expected['target']
    assert result.scheme == 'metric_position' and result.rules_version == 'p1-11-v1'
    assert result.range.model_dump() == case['context']['range']


@pytest.mark.parametrize('name', ['missing_keeps_miss', 'unknown_dose_keeps_miss'])
def test_missing_does_not_reset_misses(name):
    test_position_success_and_two_misses(next(c for c in GOLDEN if c['name'] == name))


@pytest.mark.parametrize('name', ['steps_35', 'steps_40', 'steps_38', 'lower_boundary', 'empty_sled'])
def test_range_boundary_before_load(name):
    test_position_success_and_two_misses(next(c for c in GOLDEN if c['name'] == name))


@pytest.mark.parametrize('name', ['open_hold', 'fixed_steps'])
def test_open_hold_and_fixed_steps(name):
    test_position_success_and_two_misses(next(c for c in GOLDEN if c['name'] == name))


@pytest.mark.parametrize('name', ['strong_to_weak', 'weak_to_bw', 'bw_to_added', 'added_to_bw', 'bw_to_weak', 'weak_to_strong'])
def test_band_bodyweight_weight_ladder(name):
    test_position_success_and_two_misses(next(c for c in GOLDEN if c['name'] == name))


def test_positions_are_independent_and_only_working_ordinals_count():
    from copy import deepcopy
    from api.services.progression.metric_types import MetricContext
    from api.services.progression.metric_engine import plan_metric_positions
    ctx = deepcopy(GOLDEN[0]['context'])
    ctx['working_ordinals'] = [1, 2, 3]
    second = deepcopy(ctx['history'][0])
    second['working_ordinal'] = 2
    second['snapshot']['result']['goal_met'] = False
    ctx['history'].insert(0, second)
    results = plan_metric_positions(MetricContext.model_validate(ctx)).sets
    assert [r.target.value if r.target else None for r in results] == [35, 30, None]
    assert [r.misses for r in results] == [0, 1, 0]
    # Repository assigns ordinals after excluding warmups; zero is never a position.
    with pytest.raises(ValueError):
        MetricContext.model_validate(dict(ctx, history=[dict(second, working_ordinal=0)]))


@pytest.mark.parametrize('actual,effort,count,reason,value,misses', [
    (30, 'medium', 1, 'dose_up', 35, 0),
    (37, 'failure', 1, 'effort_exceeded', 30, 0),
    (29, 'medium', 1, 'first_miss', 30, 1),
    (0, 'medium', 2, 'dose_down', 25, 0),
])
def test_actual_seconds_drive_progression(actual, effort, count, reason, value, misses):
    from copy import deepcopy
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    from api.services.progression.metric_types import MetricContext
    from api.services.progression.metric_engine import plan_metric_positions
    ctx = deepcopy(GOLDEN[0]['context'])
    snapshot = deepcopy(ctx['history'][0]['snapshot'])
    snapshot['result']['actual_seconds'] = actual
    del snapshot['result']['goal_met']
    snapshot['result'].update(effort_level=effort, effort_source='user')
    TrackingSetSnapshot.model_validate(snapshot)
    ctx['history'] = [dict(working_ordinal=1, snapshot=snapshot, at=f'2026-11-0{i + 1}T10:00:00Z') for i in range(count)]
    result = plan_metric_positions(MetricContext.model_validate(ctx)).sets[0]
    assert result.reason_code == reason
    assert result.target.value == value
    assert result.misses == misses
