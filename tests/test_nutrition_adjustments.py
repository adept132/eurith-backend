from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from api.nutrition.adjustments import Plan, Targets, adaptive_proposal, weekly_proposal


TODAY = date(2026, 11, 20)  # Friday
PLAN = Plan(1, TODAY - timedelta(days=14), Targets(D(2200), D(150), D(70), D('242.5')), 'loss', D('-.5'), D(1700))


def history(value=2200):
    return {TODAY - timedelta(days=offset): D(value) for offset in range(1, 15)}


def weights(step=D(0)):
    return {day: D(80) + step * i for i, day in enumerate(sorted(history()))}


def test_adaptive_waits_for_plan_age_and_each_week_of_evidence():
    too_new = replace(PLAN, effective_date=TODAY - timedelta(days=13))
    assert adaptive_proposal(TODAY, too_new, history(), weights()).reason == 'wait_for_observation'
    sparse = {day: value for day, value in weights().items() if (TODAY - day).days <= 10}
    assert adaptive_proposal(TODAY, PLAN, history(), sparse).reason == 'insufficient_weights'
    incomplete = {day: value for day, value in history().items() if (TODAY - day).days > 7 or day.day % 2 == 0}
    assert adaptive_proposal(TODAY, PLAN, incomplete, weights()).reason == 'insufficient_diary'


def test_adaptive_is_bounded_dated_and_preserves_protein_fat():
    result = adaptive_proposal(TODAY, PLAN, history(), weights())
    assert result.reason == 'adjustment_available'
    assert result.proposal['effective_date'] == '2026-11-21'
    assert result.proposal['target'] == {
        'kcal': '2100.000', 'protein': '150.000', 'fat': '70.000', 'carb': '217.500',
    }
    oversized = replace(PLAN, desired_weekly_rate_pct=D('-1'))
    capped = adaptive_proposal(TODAY, oversized, history(), weights()).proposal
    assert capped['target']['kcal'] == '2090.000'
    limited = replace(PLAN, floor_kcal=D(2151))
    assert adaptive_proposal(TODAY, limited, history(), weights()).reason == 'target_safety_limit'
    carb_limited = replace(PLAN, targets=replace(PLAN.targets, carb=D(10)))
    assert adaptive_proposal(TODAY, carb_limited, history(), weights()).reason == 'target_safety_limit'


def test_adaptive_holds_when_intake_or_weight_trend_do_not_support_change():
    assert adaptive_proposal(TODAY, PLAN, history(1800), weights()).reason == 'adherence_low'
    unstable = {day: D(80 if i % 2 else 85) for i, day in enumerate(sorted(history()))}
    assert adaptive_proposal(TODAY, PLAN, history(), unstable).reason == 'unstable_weights'
    on_target = weights(D('-.05714'))
    assert adaptive_proposal(TODAY, PLAN, history(), on_target).reason == 'trend_on_target'
    assert adaptive_proposal(TODAY, PLAN, history(), weights(), allocation_active=True).reason == 'weekly_allocation_active'
    upward = adaptive_proposal(TODAY, PLAN, history(), weights(D('-.12'))).proposal
    assert D(upward['target']['kcal']) > D(2200)


def week(today=TODAY, *, intake=D(2200), after=4):
    return {today - timedelta(days=offset): intake for offset in range(after + 1)}


def test_weekly_apportions_exact_excess_to_future_days_without_spill():
    eating = week()
    eating[TODAY - timedelta(days=1)] = D('2180')
    eating[TODAY] = D('2280.001')
    result = weekly_proposal(TODAY, PLAN, eating)
    assert result.reason == 'adjustment_available'
    assert result.proposal['week_start'] == '2026-11-16'
    assert result.proposal['excess_kcal'] == '60.001'
    amounts = result.proposal['targets']
    assert [row['date'] for row in amounts] == ['2026-11-21', '2026-11-22']
    assert [row['kcal'] for row in amounts] == ['2169.999', '2170.000']
    assert sum(eating.values()) + sum(D(row['kcal']) for row in amounts) == 7 * PLAN.targets.kcal
    assert all(row['protein'] == '150.000' and row['fat'] == '70.000' for row in amounts)


@pytest.mark.parametrize(('reason', 'change'), [
    ('day_not_complete', lambda eating: eating.pop(TODAY)),
    ('day_not_complete', lambda eating: eating.pop(TODAY - timedelta(days=1))),
    ('earlier_overage', lambda eating: eating.update({TODAY - timedelta(days=1): D(2201)})),
    ('no_daily_overage', lambda eating: eating.update({TODAY: D(2200)})),
    ('no_accumulated_overage', lambda eating: eating.update({TODAY - timedelta(days=1): D(2100)})),
    ('weekly_limits', lambda eating: eating.update({TODAY: D(2450)})),
])
def test_weekly_eligibility_and_no_stacking(reason, change):
    eating = week()
    eating[TODAY] = D(2300)
    change(eating)
    assert weekly_proposal(TODAY, PLAN, eating).reason == reason


def test_weekly_requires_supported_phase_remaining_days_and_safe_targets():
    eating = week(after=1)
    eating[TODAY] = D(2300)
    plan = replace(PLAN, effective_date=TODAY - timedelta(days=1), phase='maintain')
    assert weekly_proposal(TODAY, plan, eating).reason == 'adjustment_available'
    unsafe_floor = replace(plan, floor_kcal=D(2151))
    assert weekly_proposal(TODAY, unsafe_floor, eating).reason == 'weekly_limits'
    no_carbs = replace(plan, targets=replace(plan.targets, carb=D(8)))
    assert weekly_proposal(TODAY, no_carbs, eating).reason == 'weekly_limits'
    assert weekly_proposal(TODAY, replace(PLAN, phase='gain'), eating).reason == 'weekly_phase_ineligible'
    sunday = TODAY + timedelta(days=2)
    assert weekly_proposal(sunday, PLAN, week(sunday, after=6)).reason == 'week_finished'
