"""Seconds achievement uses measured time; legacy confirmations remain historical facts."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.services.exercise_tracking.dose import evaluate_goal, resolve_dose

GOLDEN = json.loads((Path(__file__).parent / 'fixtures/p111_tracking_golden.json').read_text())


def seconds_input():
    return deepcopy(GOLDEN['valid']['success_30']['snapshot'])


@pytest.mark.parametrize('actual,status', [(30, 'met'), (37, 'met'), (29, 'missed'), (0, 'missed')])
def test_seconds_actual_decides_without_confirmation(actual, status):
    data = seconds_input()
    data['result']['actual_seconds'] = actual
    del data['result']['goal_met']
    snapshot = TrackingSetSnapshot.model_validate(data)
    assert evaluate_goal(snapshot).model_dump() == dict(status=status, reason_code='actual')
    assert resolve_dose(snapshot).model_dump() == dict(value=actual, lower=actual, upper=actual, source='actual')


def test_seconds_actual_decides_with_null_confirmation():
    data = seconds_input()
    data['result'].update(actual_seconds=30, goal_met=None)
    assert evaluate_goal(TrackingSetSnapshot.model_validate(data)).model_dump() == dict(status='met', reason_code='actual')


@pytest.mark.parametrize('goal_met', [True, False, None])
def test_legacy_seconds_keep_historical_meaning(goal_met):
    data = seconds_input()
    data['result']['goal_met'] = goal_met
    snapshot = TrackingSetSnapshot.model_validate(data)
    expected = dict(status='unknown', reason_code='no_confirmation') if goal_met is None else dict(
        status='met' if goal_met else 'missed', reason_code='explicit_confirmation')
    assert evaluate_goal(snapshot).model_dump() == expected
    dose = dict(value=30, lower=30, upper=30, source='credited_target') if goal_met is True else dict(
        value=None, lower=0 if goal_met is False else None, upper=30 if goal_met is False else None, source='unknown')
    assert resolve_dose(snapshot).model_dump() == dose
    assert snapshot.result.actual_seconds is None


@pytest.mark.parametrize('guard', ['no_target', 'missing_load', 'foreign_load', 'pending', 'skipped'])
def test_actual_seconds_preserve_unknown_guards(guard):
    data = seconds_input()
    data['result']['actual_seconds'] = 37
    del data['result']['goal_met']
    if guard == 'no_target': data['target'] = None
    if guard == 'missing_load': data['result']['load'] = None
    if guard == 'foreign_load': data['result']['load']['weight_kg'] = 20
    if guard in ('pending', 'skipped'): data['result'] = dict(state=guard)
    reason = 'no_target' if guard == 'no_target' else 'not_performed' if guard in ('pending', 'skipped') else 'load_mismatch'
    assert evaluate_goal(TrackingSetSnapshot.model_validate(data)).model_dump() == dict(status='unknown', reason_code=reason)


@pytest.mark.parametrize('goal_met', [True, False])
def test_steps_retain_explicit_confirmation(goal_met):
    data = seconds_input()
    data['profile']['metric'] = data['target']['metric'] = 'steps'
    data['result']['goal_met'] = goal_met
    assert evaluate_goal(TrackingSetSnapshot.model_validate(data)).model_dump() == dict(
        status='met' if goal_met else 'missed', reason_code='explicit_confirmation')
