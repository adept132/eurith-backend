import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from uuid import uuid4


def sample():
    return json.loads((Path(__file__).parent / 'fixtures/p111_tracking_golden.json').read_text())['valid']['success_30']['snapshot']


def test_stale_revision_is_atomic():
    from api.services.exercise_tracking.writes import apply_tracking_update, TrackingWriteConflict
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    row = SimpleNamespace(performance_revision=0, performance_snapshot=None)
    first = TrackingSetSnapshot.model_validate(sample())
    apply_tracking_update(row, first, 0)
    before = deepcopy(vars(row))
    changed = sample()
    changed['target']['value'] = 40
    with pytest.raises(TrackingWriteConflict, match='tracking_revision_conflict'):
        apply_tracking_update(row, TrackingSetSnapshot.model_validate(changed), 0)
    assert vars(row) == before
    assert row.reps is None and row.is_completed


def test_repeat_retains_assignment_without_fact():
    from api.services.exercise_tracking.writes import pending_copy
    copied = pending_copy(sample())
    assert copied.target.assignment_id == sample()['target']['assignment_id'] or str(copied.target.assignment_id) == sample()['target']['assignment_id']
    assert copied.result.state == 'pending'
    assert copied.result.load is None and copied.result.goal_met is None


def test_legacy_omission_preserves_snapshot():
    from api.schemas.workouts import UpdateWorkoutSetRequest
    from api.services.exercise_tracking.writes import guard_legacy_update, TrackingWriteConflict
    row = SimpleNamespace(performance_snapshot=sample(), weight=10, reps=None, is_completed=True)
    guard_legacy_update(row, UpdateWorkoutSetRequest(notes='ok', performance_snapshot=None))
    with pytest.raises(TrackingWriteConflict, match='tracking_context_required'):
        guard_legacy_update(row, UpdateWorkoutSetRequest(weight=20))


def test_capabilities_default_off(monkeypatch):
    from api.services.exercise_tracking.config import capabilities
    monkeypatch.delenv('P111_TRACKING_ENABLED', raising=False)
    monkeypatch.delenv('P111_ACCEPT_TRACKING_V1', raising=False)
    assert capabilities()['write_enabled'] is False
    assert capabilities()['schema_versions'] == [1]


def test_history_field_assignment_cannot_override_canonical_projection():
    from api.services.workout_history import _apply_set_fields
    from api.schemas.workout_history import WorkoutHistorySetDraft
    row = SimpleNamespace(performance_snapshot=sample(), weight=10, reps=None, effort_level='medium',
                          is_completed=True, shown_target_snapshot={'saved': True})
    _apply_set_fields(row, WorkoutHistorySetDraft(client_uuid='x', set_number=1, weight=99, reps=8))
    assert row.weight == 10 and row.reps is None and row.shown_target_snapshot == {'saved': True}


def test_supported_p108_context_survives_and_native_metric_does_not_inherit_it():
    from api.services.exercise_tracking.writes import apply_tracking_update
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    value = sample()
    value['target']['assignment_id'] = str(uuid4())
    value['profile']['metric'] = value['target']['metric'] = 'reps'
    value['result']['actual_reps'] = 30
    row = SimpleNamespace(performance_revision=0, performance_snapshot=None,
                          analytics_load_snapshot={'model': 'barbell', 'input_basis': 'full'})
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(value), 0)
    assert row.analytics_load_snapshot == {'model': 'barbell', 'input_basis': 'full'}
    native = sample()
    native['target']['assignment_id'] = str(uuid4())
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(native), 1)
    assert row.analytics_load_snapshot is None


def test_body_components_projection_keeps_physical_assistance_separate():
    from api.services.exercise_tracking.writes import apply_tracking_update
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    value = sample()
    value['profile'].update(metric='reps', load_family='bodyweight', allowed_modes=['assistance_kg'], weight_basis='body_components')
    value['target'].update(metric='reps', load={'mode': 'assistance_kg', 'assistance_kg': 20})
    value['result'].update(actual_reps=30, load={'mode': 'assistance_kg', 'assistance_kg': 15})
    row = SimpleNamespace(performance_revision=0, performance_snapshot=None,
                          analytics_load_snapshot={'schema_version': 1, 'model': 'bodyweight', 'input_basis': 'body_components'})
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(value), 0)
    assert row.weight is None and row.analytics_load_snapshot['assistance_kg'] == 15


@pytest.mark.parametrize('field', ['value', 'load'])
def test_changed_assignment_requires_new_identity_and_is_atomic(field):
    from api.services.exercise_tracking.writes import apply_tracking_update, TrackingWriteConflict
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    row = SimpleNamespace(performance_revision=0, performance_snapshot=None)
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(sample()), 0)
    before = deepcopy(vars(row))
    changed = sample()
    if field == 'value':
        changed['target']['value'] = 40
    else:
        changed['target']['load']['weight_kg'] = 20
    with pytest.raises(TrackingWriteConflict, match='tracking_assignment_conflict'):
        apply_tracking_update(row, TrackingSetSnapshot.model_validate(changed), 1)
    assert vars(row) == before
    changed['target']['assignment_id'] = str(uuid4())
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(changed), 1)
    assert row.performance_revision == 2


def test_result_only_update_keeps_assignment_identity():
    from api.services.exercise_tracking.writes import apply_tracking_update
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    row = SimpleNamespace(performance_revision=0, performance_snapshot=None)
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(sample()), 0)
    changed = sample()
    changed['result']['goal_met'] = False
    apply_tracking_update(row, TrackingSetSnapshot.model_validate(changed), 1)
    assert row.performance_snapshot['target']['assignment_id'] == sample()['target']['assignment_id']
