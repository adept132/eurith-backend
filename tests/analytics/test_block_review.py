from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from api.services.analytics.block_review import completed_review
from api.services.analytics.load import normalize_set
from api.services.analytics.types import ResolvedPeriod

START = datetime(2026, 10, 1, tzinfo=timezone.utc)


def day(offset):
    return (START + timedelta(days=offset)).date()


def build(raw, facts, weights, *, missed=(), foreign=(), deload=(), phases=(),
          setups=None, efforts=None, measurements=(), goal=None):
    rows, workouts, calendar = [], [], []
    for index, weight in enumerate(weights):
        when = START + timedelta(days=index, hours=11)
        wid = index + 1
        bid = 2 if index in foreign else 1
        calendar.append(dict(id=wid, target_date=when.date(), block_id=1,
            obligation_uuid=f'day-{wid}', obligation_origin_date=when.date(),
            obligation_snapshot={'block_id': 1}, actual_workout_session_id=wid
            if index not in missed and bid == 1 else None))
        if weight is None:
            continue
        workouts.append(dict(id=wid, status='finished', finished_at=when, training_block_id=bid))
        rows.append(normalize_set(raw(workout_id=wid, set_id=wid, started_at=when,
            finished_at=when, weight_kg=Decimal(weight), reps=1, is_deload=index in deload,
            setup_id=setups[index] if setups else None, effort_level=efforts[index] if efforts else None)))
    end = len(weights) - 1
    period = ResolvedPeriod(day(0), day(end), 'UTC', START, START + timedelta(days=end + 1), 1)
    return facts(rows, period=period, calendar=calendar, global_workouts=workouts,
        blocks=[dict(id=1, phases=list(phases), review_goal_snapshot=goal)], measurements=list(measurements),
        catalog_mappings=[dict(exercise_id=101, name='Bench', main_muscle_group='chest',
                               secondary_muscle_groups=[])])


def phase(number, tier, days):
    return dict(phase_number=number, name=tier, effort_tier=tier, length_days=days)


def review(facts, windows=()):
    return completed_review(facts, windows, 1, facts.period.end)


@pytest.mark.parametrize(('weights', 'result'), [
    ([100, 100, 102], 'insufficient'),
    ([100, 100, 102, 102], 'progress'),
    ([100, 100, 98, 98], 'decline'),
    ([100, 100, '101.999', '101.999'], 'stable'),
    ([100, 100, 100, 102, 102, 102], 'progress'),
])
def test_strength_thresholds(raw, facts, weights, result):
    item = review(build(raw, facts, weights))['exercises'][0]
    assert item.result == result
    assert len(item.workout_ids) == (0 if len(weights) < 4 else len(weights))


def test_same_day_foreign_block_does_not_enter_review(raw, facts):
    data = build(raw, facts, [100, 100, 100, 100, 200], foreign=(4,))
    when = data.window_sets[-2].finished_at + timedelta(hours=1)
    data.window_sets[-1] = replace(data.window_sets[-1], started_at=when, finished_at=when)
    data.global_workouts[-1]["finished_at"] = when
    item = review(data)['exercises'][0]
    assert item.workout_ids == (1, 2, 3, 4)
    assert item.delta_pct == 0


def test_changed_setup_limits_strength_and_plateau(raw, facts):
    item = review(build(raw, facts, [100] * 6, setups=['a'] * 3 + ['b'] * 3))['exercises'][0]
    assert item.result == 'insufficient'
    assert item.limitation == 'changed_equipment'


def test_last_proven_deload_uses_two_sessions_on_each_side(raw, facts):
    data = build(raw, facts, [100] * 10, deload=(2, 5), phases=(
        phase(1, 'heavy', 2), phase(2, 'deload', 1), phase(3, 'heavy', 2),
        phase(4, 'deload', 3), phase(5, 'heavy', 2)))
    result = review(data)
    assert result['result'] == 'plateau'
    assert result['exercises'][0].post_deload_workout_ids == (4, 5, 9, 10)
    assert result['counts']['plateau'] == 1


def test_same_change_full_schedule_and_misses_choose_different_steps(raw, facts):
    weights = [100] * 12
    phases = (phase(1, 'heavy', 4), phase(2, 'deload', 2), phase(3, 'heavy', 6))
    full = review(build(raw, facts, weights, deload=(4, 5), phases=phases))
    missed = (0, 1, 8, 9)
    partial = review(build(raw, facts, [None if i in missed else 100 for i in range(12)],
                           missed=missed, deload=(4, 5), phases=phases))
    assert full['exercises'][0].delta_pct == partial['exercises'][0].delta_pct == 0
    assert full['recommendation'] == 'shift_reps'
    assert partial['recommendation'] == 'review_schedule'
    assert partial['missed_days'] == 4


def test_incomplete_calendar_preserves_strength(raw, facts):
    data = build(raw, facts, [100, 100, 102, 102])
    data.calendar.pop()
    result = review(data)
    assert result['result'] == 'progress'
    assert result['missed_days'] is None
    assert result['collect_reason'] == 'calendar'


def test_exact_volume_boundary_and_partial_plan(raw, facts):
    data = build(raw, facts, [100] * 4)
    complete = SimpleNamespace(start_date=day(0), end_date=day(3), muscles={'chest': {'prescribed': 6}})
    partial = SimpleNamespace(start_date=day(0), end_date=day(1), muscles={'chest': {'prescribed': 6}})
    result = review(data, [complete])
    assert result['recommendation'] == 'review_volume'
    assert result['volume_gap'].performed == 4
    assert result['volume_gap'].prescribed == 6
    result = review(data, [partial])
    assert result['volume_gap'] is None
    assert not result['volume_plan_available']


@pytest.mark.parametrize(('n', 'rated', 'expected'), [(5, 3, 'collect_data'), (7, 4, 'collect_data'),
                                                        (6, 4, 'review_effort')])
def test_effort_threshold(raw, facts, n, rated, expected):
    result = review(build(raw, facts, [100] * n, efforts=['light'] * rated + [None] * (n-rated)))
    assert result['recommendation'] == expected


def test_historical_body_target_uses_paired_measurements(raw, facts):
    measurements = [dict(id=i, metric_key='weight', value=value, source='body_measurement',
                         measured_on=day(offset)) for i, (offset, value) in enumerate([(0, 80), (9, 82)], 1)]
    data = build(raw, facts, [100] * 10, measurements=measurements,
                 goal=dict(version=1, goal_type='bodyweight', metric_key='weight', target_value=83,
                           source='primary_goal_at_block_start'))
    change = review(data)['body_changes'][0]
    assert change.goal_trend == 'towards_target'
    assert change.before_date == day(0) and change.after_date == day(9)
    assert change.delta == 2


def test_latest_setup_without_enough_sessions_keeps_the_previous_eligible_series(raw, facts):
    data = build(raw, facts, [100, 100, 103, 103, 200], setups=['a'] * 4 + ['b'])
    item = review(data)['exercises'][0]
    assert item.result == 'progress'
    assert item.workout_ids == (1, 2, 3, 4)
    assert item.limitation == 'changed_equipment'


def test_foreign_workout_is_not_an_extra_or_valid_completion(raw, facts):
    data = build(raw, facts, [100] * 6, foreign=(5,))
    assert review(data)['extra_workouts'] == 0
    data.calendar[-1]['actual_workout_session_id'] = 6
    result = review(data)
    assert result['calendar_complete'] is False
    assert result['missed_days'] is None



def test_complete_volume_snapshot_with_incomplete_calendar_is_still_actionable(raw, facts):
    data = build(raw, facts, [100] * 4)
    data.calendar.pop()
    window = SimpleNamespace(start_date=day(0), end_date=day(3), muscles={'chest': {'prescribed': 7}})
    result = review(data, [window])
    assert not result['calendar_complete']
    assert result['volume_plan_available']
    assert result['recommendation'] == 'review_volume'
