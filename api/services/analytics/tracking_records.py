"""Native two-dimensional records. No scalar score and no notification writes."""
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Sequence

from api.schemas.exercise_tracking import TrackingLoad, TrackingSetSnapshot, ResolvedDose
from api.services.exercise_tracking.compatibility import recommendation_key, compare_tracking_load


@dataclass(frozen=True)
class TrackingRecordPoint:
    set_uuid: str
    exercise_ref: int
    metric: str
    load: TrackingLoad | None
    dose: ResolvedDose
    context: TrackingSetSnapshot
    at: datetime
    # Repository order after finished_at: workout, exercise order/instance, set
    # number/ID. UUID is identity only and must never determine chronology.
    chronology: tuple[int, ...] = ()


def record_scope_key(exercise_id: int, gym_scope: str) -> str:
    """P1-08 scope deliberately has no physical apparatus identity."""
    return json.dumps([exercise_id, gym_scope], separators=(',', ':'))


def _context_key(point):
    # Ordinary weight x reps retains the exercise-wide P1-08 physical scope.
    snapshot = point.context
    if point.metric == 'reps' and snapshot.profile.load_family == 'external':
        return (point.exercise_ref, point.metric, snapshot.profile.weight_basis,
                snapshot.profile.implement_count)
    return (point.exercise_ref, recommendation_key(snapshot))


def _comparison(left, right, orders):
    if _context_key(left) != _context_key(right) or left.load is None or right.load is None:
        return 'incomparable'
    # Only actual performed loads determine records. Assignment targets do not
    # erase the comparability of a valid actual performance.
    return compare_tracking_load(left.load, right.load, orders)


def _numeric(point):
    return point is not None and point.load is not None and point.dose.value is not None and point.dose.value > 0


def _chronology(point):
    # Stable sort preserves source order for manually supplied legacy points
    # without explicit chronology; all repository-adapted points provide it.
    return point.at, point.chronology


def _dominates(left, right, orders, *, strict=False):
    relation = _comparison(left, right, orders)
    return (relation in {'equal', 'harder'} and left.dose.value >= right.dose.value
            and (not strict or relation == 'harder' or left.dose.value > right.dose.value))


def tracking_record_frontier(points: Sequence[TrackingRecordPoint], *, orders=None) -> tuple[TrackingRecordPoint, ...]:
    orders = orders or {}
    # Evaluate against every retained compatible observation, including those
    # outside the display period. Equal achievements retain their first source.
    candidates = sorted(filter(_numeric, points), key=_chronology)
    # Compatibility is not transitive across band revisions. A discarded point
    # can still dominate a later observation of that same physical band.
    return tuple(point for index, point in enumerate(candidates) if not any(
        _dominates(other, point, orders, strict=other_index > index)
        for other_index, other in enumerate(candidates) if other_index != index))


def tracking_record_history(points, *, as_of: datetime, orders=None):
    orders = orders or {}
    history, events, baselines, reasons = [], [], [], set()
    for point in sorted((p for p in points if _numeric(p) and p.at <= as_of), key=_chronology):
        comparable = [p for p in history if _comparison(point, p, orders) != 'incomparable']
        # Keep incomparable observations as evidence: dropping them could
        # manufacture a PR after reorder/replacement or apparatus changes.
        incomplete = any(_comparison(point, p, orders) == 'incomparable' for p in history
                         if p.exercise_ref == point.exercise_ref and p.metric == point.metric)
        if incomplete:
            reasons.add('incomparable_history')
        dominated = any(_dominates(p, point, orders) for p in comparable)
        if not comparable or incomplete:
            if not dominated:
                baselines.append(point)
        elif not dominated:
            events.append(point)
        history.append(point)
    return dict(frontier=tracking_record_frontier(history, orders=orders), events=events,
                baselines=baselines, reasons=tuple(sorted(reasons)))
