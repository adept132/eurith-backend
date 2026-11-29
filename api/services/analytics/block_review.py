"""Interpret block facts without making or persisting a planning decision."""
from collections import Counter, defaultdict
from datetime import date, timedelta
from math import isclose
from statistics import mean
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from api.schemas.block_review import BodyChange, ExerciseReview, GoalSnapshot, StrengthObservation, VolumeGap
from api.services.analytics.context import adherence_summary, body_changes
from api.services.analytics.effort import effort_summary
from api.services.analytics.load import load_basis
from api.services.analytics.policy import eligible
from api.services.analytics.strength import session_points, strength_change
from api.services.analytics.types import Coverage, Metric
from api.services.analytics.snapshots import saved_phase_deload
from api.services.periodization import phases as phase_ops
from api.services.periodization.params import DELOAD_TIER
from api.services.volume.measure import contribution, is_volume_row
from api.services.volume.params import ADHERENCE_MIN_RATIO, PRESCRIPTION_GAP_MIN_SETS

MIN_STRENGTH_SESSIONS = 4
MEANINGFUL_CHANGE_PCT = 2.0
MIN_EFFORT_SETS = 4
MIN_EFFORT_COVERAGE = 0.6
HIGH_RIR = 3.0
OUTCOMES = ('progress', 'decline', 'stable', 'plateau', 'insufficient')


def _setup(row):
    context = row.load_context or {}
    return (row.gym_id, row.setup_id, load_basis(context), context.get('model'),
            context.get('model_id'), context.get('rep_basis') if context.get('model') == 'dumbbell' else None)


def _meaningful(delta):
    return abs(delta) >= MEANINGFUL_CHANGE_PCT or isclose(
        abs(delta), MEANINGFUL_CHANGE_PCT, rel_tol=0, abs_tol=1e-9)


def _observations(points, workout_ids, zone):
    included = set(workout_ids)
    return [StrengthObservation(workout_id=p.workout_id, date=p.at.astimezone(zone).date(), e1rm=p.e1rm)
            for p in points if p.workout_id in included]


def _exercise_review(exercise_id, name, rows, deload, proven_workouts, full_schedule, zone):
    work_sets = sum(eligible(row, 'work_sets') for row in rows)
    working = [row for row in rows if row.is_deload is not True and eligible(row, 'work_sets')]
    effort = effort_summary(working)
    targets = [(row.performance_snapshot or {}).get('target') or {} for row in working]
    target_values = [value for target in targets if type(value := target.get('target_rir')) is int
                     and 0 <= value <= 4]
    target_rir = Metric(mean(target_values) if target_values else None,
                        None if target_values else 'missing_target_rir', Coverage(len(target_values), len(working)))
    groups = defaultdict(list)
    for row in rows:
        groups[_setup(row)].append(row)
    series = [[point for point in session_points(group) if point.e1rm is not None
               and point.is_deload is not True] for group in groups.values()]
    available = [points for points in series if points]
    sufficient = [points for points in available if len(points) >= MIN_STRENGTH_SESSIONS]
    comparable = max(sufficient or available, key=lambda points: (
        points[-1].at, points[-1].workout_id, points[-1].source_set_id), default=[])
    change = strength_change(comparable)
    delta = change.delta_pct
    result = 'insufficient'
    if delta is not None:
        result = ('progress' if delta > 0 else 'decline') if _meaningful(delta) else 'stable'
    kept = {point.workout_id for point in comparable}
    excluded = {point.workout_id for points in available for point in points} - kept
    limitation = 'changed_equipment' if len(available) > 1 else ('insufficient_sessions' if delta is None else None)

    post = None
    if deload is not None and limitation is None:
        start, end = deload
        verified = [point for point in comparable if point.is_deload is False
                    and point.workout_id in proven_workouts]
        before = [point for point in verified if point.at.astimezone(zone).date() < start]
        after = [point for point in verified if point.at.astimezone(zone).date() > end]
        if len(before) >= 2 and len(after) >= 2:
            post = strength_change(before[-2:] + after[-2:])
            if (result == 'stable' and full_schedule and post.delta_pct is not None
                    and not _meaningful(post.delta_pct)):
                result = 'plateau'

    return ExerciseReview(exercise_id=exercise_id, name=name, result=result,
        delta_pct=delta, workout_ids=change.workout_ids, limitation=limitation,
        comparable_sessions=len(kept), excluded_sessions=len(excluded), work_sets=work_sets, effort=effort, target_rir=target_rir,
        observations=_observations(comparable, change.workout_ids, zone),
        post_deload_delta_pct=post.delta_pct if post else None,
        post_deload_workout_ids=post.workout_ids if post else (),
        post_deload_observations=_observations(comparable, post.workout_ids, zone) if post else [])


def _last_deload(block, period, proven_dates):
    try:
        phases = phase_ops.from_json(block.get('phases') or [])
    except (TypeError, ValueError, KeyError):
        return None
    if any(phase.length_days <= 0 for phase in phases):
        return None
    if len({phase.phase_number for phase in phases}) != len(phases):
        return None

    cursor = period.start
    last = None
    for phase in phases:
        if cursor > period.end:
            break
        duration = min(phase.length_days, (period.end - cursor).days + 1)
        end = cursor + timedelta(days=duration - 1)
        if phase.effort_tier == DELOAD_TIER and any(cursor <= day <= end for day in proven_dates):
            last = cursor, end
        cursor = end + timedelta(days=1)
    return last


def _summarize(counts):
    if counts['progress'] and (counts['decline'] or counts['plateau']):
        return 'mixed'
    return next((value for value in ('decline', 'progress', 'plateau', 'stable') if counts[value]), 'insufficient')


def _volume_gap(period, windows, rows, catalog, zone):
    """Use the P0-09 planned and performed effective-set basis for the same dates."""
    windows = [window for window in windows if period.start <= window.start_date
               <= window.end_date <= period.end and window.muscles]
    daily = defaultdict(lambda: defaultdict(float))
    unmapped_dates = set()
    for row in rows:
        if row.circuit_fact is not None or not is_volume_row(row):
            continue
        day = row.finished_at.astimezone(zone).date()
        mapping = catalog.get(row.exercise_id, {})
        parts = contribution(mapping.get('main_muscle_group'), mapping.get('secondary_muscle_groups'), 1)
        if not parts:
            unmapped_dates.add(day)
        for muscle, part in parts.items():
            daily[day][muscle] += part.effective

    def compare(plan, start, end):
        if any(start <= day <= end for day in unmapped_dates):
            return False, None
        prescribed = defaultdict(float)
        for window in plan:
            for muscle, values in window.muscles.items():
                prescribed[muscle] += values.get('prescribed') or 0
        if not any(target > 0 for target in prescribed.values()):
            return False, None
        performed = defaultdict(float)
        for day, muscles in daily.items():
            if start <= day <= end:
                for muscle, value in muscles.items():
                    performed[muscle] += value
        candidates = [VolumeGap(muscle=muscle, prescribed=target, performed=performed[muscle],
                                start_date=start, end_date=end)
                      for muscle, target in prescribed.items() if target > 0
                      and target - performed[muscle] >= PRESCRIPTION_GAP_MIN_SETS
                      and performed[muscle] / target < ADHERENCE_MIN_RATIO]
        return True, min(candidates, key=lambda gap: (
            gap.performed / gap.prescribed, gap.performed - gap.prescribed, gap.muscle), default=None)

    cursor = period.start
    for window in windows:
        if window.start_date != cursor:
            break
        cursor = window.end_date + timedelta(days=1)
    else:
        if cursor > period.end:
            available, gap = compare(windows, period.start, period.end)
            return available, gap, None
    if windows:
        window = max(windows, key=lambda item: (item.end_date - item.start_date, item.end_date))
        _, gap = compare([window], window.start_date, window.end_date)
        return False, None, gap
    return False, None, None


def _review_goal(block):
    snapshot = block.get('review_goal_snapshot')
    if snapshot:
        try:
            return GoalSnapshot.model_validate(snapshot)
        except ValidationError:
            return None
    return None


def _body_review(facts, goal):
    measurements = body_changes(facts.measurements, facts.period)['metrics']
    changes = []
    for key, values in measurements.items():
        if values['delta'] is None or key == 'height':
            continue
        first, last = values['before'], values['after']
        trend = None
        if goal and key == goal.metric_key and goal.target_value is not None:
            before = abs(first['value'] - goal.target_value)
            after = abs(last['value'] - goal.target_value)
            if isclose(after, 0, abs_tol=1e-9):
                trend = 'at_target'
            elif isclose(after, before, abs_tol=1e-9):
                trend = 'unchanged'
            else:
                trend = 'towards_target' if after < before else 'away_from_target'
        changes.append(BodyChange(metric=key, before=first['value'], after=last['value'], delta=values['delta'],
            before_date=first['date'], after_date=last['date'], before_date_estimated=first['date_estimated'],
            after_date_estimated=last['date_estimated'], unit={'weight': 'kg', 'body_fat': 'percent'}.get(key, 'cm'),
            goal_trend=trend))
    return changes


def _effort_adequate(item):
    rir = item.effort.mean_rir
    coverage = rir.coverage
    return (rir.value is not None and coverage is not None and coverage.used >= MIN_EFFORT_SETS
            and coverage.used >= MIN_EFFORT_COVERAGE * coverage.total)


def _recommend(exercises, adherence, trusted_calendar, gap, goal, changes):
    planned = adherence['planned_days']
    if trusted_calendar and planned and adherence['completed_days'] / planned < ADHERENCE_MIN_RATIO:
        return 'review_schedule', None, None
    if gap is not None:
        return 'review_volume', None, None

    target = goal.exercise_id if goal else None
    ranked = sorted(exercises, key=lambda item: (
        item.exercise_id != target, -item.comparable_sessions, item.exercise_id))
    for item in ranked:
        if item.result == 'plateau':
            return 'shift_reps', item.exercise_id, None
    for item in ranked:
        if item.result in {'stable', 'decline'} and _effort_adequate(item) and item.effort.mean_rir.value >= HIGH_RIR:
            return 'review_effort', item.exercise_id, None
    decline = min((item for item in ranked if item.result == 'decline'),
                  key=lambda item: item.delta_pct, default=None)
    if decline is not None:
        return 'review_exercise', decline.exercise_id, None
    if any(item.result == 'progress' for item in ranked) and trusted_calendar and planned:
        return 'keep_plan', None, None
    if not trusted_calendar:
        reason = 'calendar'
    elif goal and goal.metric_key and all(item.metric != goal.metric_key for item in changes):
        reason = 'measurements'
    elif not ranked or all(item.result == 'insufficient' for item in ranked):
        reason = 'strength'
    elif any(item.result == 'stable' and not _effort_adequate(item) for item in ranked):
        reason = 'effort'
    else:
        reason = 'trend'
    return 'collect_data', None, reason


def completed_review(facts, windows, block_id: int, today: date) -> dict:
    period = facts.period
    zone = ZoneInfo(period.timezone)
    block = next((item for item in facts.blocks if item['id'] == block_id), {})
    goal = _review_goal(block)
    membership = {workout['id']: workout.get('training_block_id') for workout in facts.global_workouts}
    workouts = [workout for workout in facts.global_workouts if membership[workout['id']] in {None, block_id}]
    adherence = adherence_summary(facts.calendar, workouts, today=today, period=period, is_closed=True)
    obligations = {entry['obligation_uuid'] for entry in adherence['obligations'] if entry['obligation_uuid']}
    conflicting_link = any(
        membership.get(row.get('actual_workout_session_id')) not in {None, block_id}
        and str(row.get('obligation_uuid')) in obligations for row in facts.calendar
    )
    trusted_calendar = adherence['reason'] is None and not conflicting_link
    linked = {workout_id for entry in adherence['obligations'] for workout_id in entry['workout_ids']}
    proven = {wid for wid, bid in membership.items() if bid == block_id or (bid is None and wid in linked)}
    rows = [row for row in facts.window_sets if membership.get(row.workout_id) in {None, block_id}]
    deload_dates = {row.finished_at.astimezone(zone).date() for row in rows
                    if row.is_deload is True and row.workout_id in proven}
    for workout in workouts:
        if workout['id'] not in proven or not period.start_at <= workout['finished_at'] < period.end_exclusive:
            continue
        snapshot = workout.get('analytics_snapshot')
        is_deload = snapshot.get('is_deload') if snapshot is not None else saved_phase_deload(
            block.get('phases'), workout.get('mesocycle_phase'))
        if is_deload is True:
            deload_dates.add(workout['finished_at'].astimezone(zone).date())
    deload = _last_deload(block, period, deload_dates)
    catalog = {item['exercise_id']: item for item in facts.catalog_mappings}
    by_exercise = defaultdict(list)
    for row in rows:
        by_exercise[row.exercise_id].append(row)
    full_schedule = trusted_calendar and adherence['planned_days'] > 0 and adherence['missed_days'] == 0
    exercises = [_exercise_review(eid, catalog.get(eid, {}).get('name'), group, deload, proven, full_schedule, zone)
                 for eid, group in sorted(by_exercise.items())]
    exercises = [item for item in exercises if item.work_sets > 0]
    counted = Counter(item.result for item in exercises)
    counts = {key: counted[key] for key in OUTCOMES}
    volume_available, gap, partial = _volume_gap(period, windows, rows, catalog, zone)
    changes = _body_review(facts, goal)
    recommendation, exercise_id, collect_reason = _recommend(exercises, adherence, trusted_calendar, gap, goal, changes)
    work_sets = sum(item.work_sets for item in exercises)
    return dict(result=_summarize(counts), counts=counts, exercises=exercises, recommendation=recommendation,
                recommended_exercise_id=exercise_id, collect_reason=collect_reason, calendar_complete=trusted_calendar,
                planned_days=adherence['planned_days'] if trusted_calendar else None,
                completed_days=adherence['completed_days'] if trusted_calendar else None,
                missed_days=adherence['missed_days'] if trusted_calendar else None, extra_workouts=adherence['extra_workouts'],
                work_sets=work_sets, work_sets_per_7_days=work_sets * 7 / ((period.end - period.start).days + 1),
                volume_plan_available=volume_available, volume_gap=gap, partial_volume_gap=partial,
                deload_start=deload[0] if deload else None, deload_end=deload[1] if deload else None,
                goal=goal, body_changes=changes)
