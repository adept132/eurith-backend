from decimal import Decimal
from api.services.models import WorkoutSessionSet
from api.services.exercise_tracking.legacy import LegacySetFact, read_tracking_set


def test_catalog_metric_change_does_not_relabel_history():
    row = WorkoutSessionSet(weight=Decimal("12.50"), reps=8, set_type="normal", is_completed=True, shown_target_snapshot={"goal_met": None})
    fact = read_tracking_set(row)
    assert isinstance(fact, LegacySetFact)
    assert fact.weight == Decimal("12.50") and fact.reps == 8
    assert fact.shown_target_snapshot == {"goal_met": None}
    assert not hasattr(fact, "metric")


def test_invalid_new_snapshot_is_not_silently_legacy():
    import pytest
    row = WorkoutSessionSet(performance_snapshot={"schema_version": 2})
    with pytest.raises(Exception):
        read_tracking_set(row)
