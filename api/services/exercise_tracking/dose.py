from api.schemas.exercise_tracking import TrackingSetSnapshot, ResolvedDose, GoalEvaluation
from .compatibility import compare_tracking_load


def resolve_dose(snapshot: TrackingSetSnapshot) -> ResolvedDose:
    r, t = snapshot.result, snapshot.target
    if r.state != 'performed':
        return ResolvedDose(value=None, lower=None, upper=None, source='not_performed')
    actual = r.actual_reps if snapshot.profile.metric == 'reps' else r.actual_seconds
    if actual is not None:
        return ResolvedDose(value=actual, lower=actual, upper=actual, source='actual')
    if snapshot.profile.metric != 'reps' and t is not None and r.goal_met is True:
        return ResolvedDose(value=t.value, lower=t.value, upper=t.value, source='credited_target')
    missed = r.goal_met is False and t is not None
    return ResolvedDose(value=None, lower=0 if missed else None, upper=t.value if missed else None, source='unknown')


def evaluate_goal(snapshot: TrackingSetSnapshot) -> GoalEvaluation:
    r,t = snapshot.result,snapshot.target
    def answer(status, reason): return GoalEvaluation(status=status, reason_code=reason)
    if r.state != 'performed': return answer('unknown', 'not_performed')
    if t is None: return answer('unknown', 'no_target')
    if r.load is None or compare_tracking_load(r.load,t.load,{}) != 'equal':
        return answer('unknown', 'load_mismatch')
    if snapshot.profile.metric == 'seconds' and r.actual_seconds is not None:
        return answer('met' if r.actual_seconds >= t.value else 'missed', 'actual')
    if snapshot.profile.metric == 'reps':
        if r.actual_reps is None: return answer('unknown', 'no_actual')
        met = r.actual_reps >= t.value
    else:
        if r.goal_met is None: return answer('unknown','no_confirmation')
        met = r.goal_met
    return answer('met' if met else 'missed', 'actual' if snapshot.profile.metric == 'reps' else 'explicit_confirmation')
