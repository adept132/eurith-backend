"""Native two-dimensional records. No scalar score and no notification writes."""
from dataclasses import dataclass
from datetime import datetime
import json
from typing import Sequence
from bisect import bisect_left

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


def _comparisons(points, orders):
    # Scope serialization is immutable within this calculation. Computing it
    # for every pair made a 1000-point native history take tens of seconds.
    # Keep every original observation: band comparability is non-transitive.
    keys = {id(point): _context_key(point) for point in points}
    numeric = {id(point): (point.load.mode,
        -point.load.assistance_kg if point.load.mode == 'assistance_kg' else point.load.weight_kg)
        for point in points if point.load is not None and point.load.mode in
        {'external_weight', 'added_weight', 'assistance_kg'}}
    def compare(left, right):
        if keys[id(left)] != keys[id(right)] or left.load is None or right.load is None:
            return 'incomparable'
        a, b = numeric.get(id(left)), numeric.get(id(right))
        if a is not None and b is not None and a[0] == b[0]:
            return 'equal' if a[1] == b[1] else 'harder' if a[1] > b[1] else 'easier'
        return compare_tracking_load(left.load, right.load, orders)
    return compare


def _numeric_axes(points):
    """Only a single proved transitive numeric scale admits the fast path.

    Never infer transitivity from nominal band kg, revisions or physical scope.
    """
    if not points:
        return None
    mode = points[0].load.mode
    if mode not in {'external_weight', 'added_weight', 'assistance_kg', 'bodyweight'}:
        return None
    key = _context_key(points[0])
    if any(p.load.mode != mode or _context_key(p) != key for p in points):
        return None
    return [-p.load.assistance_kg if mode == 'assistance_kg' else
            0 if mode == 'bodyweight' else p.load.weight_kg for p in points]


def _numeric_frontier(points, axes):
    # Highest load first, then dose, then original chronology for exact ties.
    best, retained = float('-inf'), set()
    for index in sorted(range(len(points)), key=lambda i:(-axes[i],-points[i].dose.value,i)):
        if points[index].dose.value > best:
            retained.add(index)
            best = points[index].dose.value
    return tuple(p for i,p in enumerate(points) if i in retained)


def tracking_record_frontier(points: Sequence[TrackingRecordPoint], *, orders=None, _compare=None) -> tuple[TrackingRecordPoint, ...]:
    orders = orders or {}
    # Evaluate against every retained compatible observation, including those
    # outside the display period. Equal achievements retain their first source.
    candidates = sorted(filter(_numeric, points), key=_chronology)
    axes = _numeric_axes(candidates)
    if axes is not None:
        return _numeric_frontier(candidates, axes)
    compare = _compare or _comparisons(candidates, orders)
    # Compatibility is not transitive across band revisions. A discarded point
    # can still dominate a later observation of that same physical band.
    return tuple(point for index, point in enumerate(candidates) if not any(
        compare(other, point) in {'equal', 'harder'} and other.dose.value >= point.dose.value
        and (other_index < index or compare(other, point) == 'harder' or other.dose.value > point.dose.value)
        for other_index, other in enumerate(candidates) if other_index != index))


def tracking_record_history(points, *, as_of: datetime, orders=None):
    orders = orders or {}
    history, events, baselines, reasons = [], [], [], set()
    candidates = sorted((p for p in points if _numeric(p) and p.at <= as_of), key=_chronology)
    axes = _numeric_axes(candidates)
    if axes is not None:
        # Prefix maximum on descending load coordinates answers whether any
        # earlier equal/harder load already achieved at least this dose.
        coordinates = sorted(set(-a for a in axes))
        tree = [float('-inf')] * (len(coordinates)+1)
        for index,point in enumerate(candidates):
            position = bisect_left(coordinates,-axes[index])+1
            cursor, best = position, float('-inf')
            while cursor:
                best = max(best,tree[cursor]);cursor -= cursor & -cursor
            if index == 0:
                baselines.append(point)
            elif best < point.dose.value:
                events.append(point)
            cursor = position
            while cursor < len(tree):
                tree[cursor] = max(tree[cursor],point.dose.value);cursor += cursor & -cursor
        return dict(frontier=_numeric_frontier(candidates,axes),events=events,baselines=baselines,reasons=())
    compare = _comparisons(candidates, orders)
    for point in candidates:
        # Keep incomparable observations as evidence: dropping them could
        # manufacture a PR after reorder/replacement or apparatus changes.
        incomplete, dominated, comparable = False, False, False
        for previous in history:
            relation = compare(previous, point)
            if relation == 'incomparable':
                incomplete |= previous.exercise_ref == point.exercise_ref and previous.metric == point.metric
            else:
                comparable = True
                dominated |= relation in {'equal', 'harder'} and previous.dose.value >= point.dose.value
        if incomplete:
            reasons.add('incomparable_history')
        if not comparable or incomplete:
            if not dominated:
                baselines.append(point)
        elif not dominated:
            events.append(point)
        history.append(point)
    return dict(frontier=tracking_record_frontier(history, orders=orders, _compare=compare), events=events,
                baselines=baselines, reasons=tuple(sorted(reasons)))
