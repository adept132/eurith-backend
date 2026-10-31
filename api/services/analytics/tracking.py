"""Native metric observations and coverage, separate from P1-08 numeric loads."""
from collections import defaultdict
from api.schemas.exercise_tracking import TrackingSetSnapshot, P111_RECORD_RULES_VERSION
from api.services.exercise_tracking.dose import resolve_dose
from api.services.volume.measure import is_working_row
from .tracking_records import TrackingRecordPoint, tracking_record_history
from .types import Coverage


def tracking_point(row):
    if row.performance_snapshot is None or not is_working_row(row) or row.finished_at is None:
        return None
    snapshot = TrackingSetSnapshot.model_validate(row.performance_snapshot)
    return TrackingRecordPoint(set_uuid=getattr(row, 'set_uuid', None) or str(row.set_id),
        exercise_ref=row.exercise_id, metric=snapshot.profile.metric, load=snapshot.result.load,
        dose=resolve_dose(snapshot), context=snapshot, at=row.finished_at,
        chronology=(row.workout_id, row.exercise_order, row.exercise_instance_id, row.set_number, row.set_id))


def tracking_series(rows, history_rows, *, as_of, orders=None, record_rows=None, record_as_of=None):
    """Visible observations; chronology/frontier are independent of chart range.

    A preview baseline excludes the active workout and later performances, while
    chart events still describe the full chronology at the request's upper bound.
    """
    from api.schemas.analytics import TrackingSeries
    visible, history, baseline = defaultdict(list), defaultdict(list), defaultdict(list)
    for source, target, cutoff in ((rows, visible, as_of), (history_rows, history, as_of),
            (record_rows if record_rows is not None else history_rows, baseline, record_as_of or as_of)):
        for row in source:
            if row.finished_at is None or row.finished_at > cutoff:
                continue
            point = tracking_point(row)
            if point is not None:
                target[point.metric].append(point)
    result = []
    for metric in sorted(visible.keys() | history.keys() | baseline.keys()):
        points = visible[metric]
        records = tracking_record_history(history[metric], as_of=as_of, orders=orders)
        prior = tracking_record_history(baseline[metric], as_of=record_as_of or as_of, orders=orders)
        ids = {p.set_uuid for p in points}
        reasons = set(records['reasons'])
        if any(p.dose.value is None for p in points):
            reasons.add('unknown_dose')
        if any(p.load is None for p in points):
            reasons.add('unknown_load')
        relevant_bands = {(p.load.band.set_id, p.load.band.order_revision)
            for p in [*history[metric], *baseline[metric], *points]
            if p.load is not None and p.load.band is not None}
        band_orders = [dict(set_id=str(set_id), order_revision=revision,
            band_ids=[str(band_id) for band_id in identities])
            for (set_id, revision), identities in sorted((orders or {}).items(), key=lambda item: (str(item[0][0]), item[0][1]))
            if (set_id, revision) in relevant_bands]
        result.append(TrackingSeries(metric=metric, points=points,
            band_orders=band_orders, record_history=baseline[metric],
            coverage=Coverage(sum(p.dose.value is not None and p.load is not None for p in points), len(points)),
            reasons=tuple(sorted(reasons)), tracking_rules_version=P111_RECORD_RULES_VERSION,
            record_frontier=prior['frontier'], record_events=[p for p in records['events'] if p.set_uuid in ids],
            record_baselines=[p for p in records['baselines'] if p.set_uuid in ids]))
    return result
