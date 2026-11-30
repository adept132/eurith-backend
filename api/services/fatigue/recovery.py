"""Read-time recovery estimates; historical records and automation stay unchanged."""
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import math
from typing import Literal, Mapping

from api.services.progression.params import EFFORT_TO_RIR, DEFAULT_RIR
from . import core
from .params import FatigueParams


@dataclass(frozen=True)
class RecoveryObservation:
    at: datetime
    systemic_au: float | None
    muscle_au: Mapping[str, float]
    muscles: tuple[str, ...]
    source: Literal['legacy', 'canonical', 'planned']
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class RecoveryHistory:
    state: Literal['no_history', 'building_history', 'ready', 'returning', 'inactive', 'limited_data']
    source: Literal['none', 'legacy', 'canonical', 'mixed']
    history_days: int
    remaining_days: int
    gap_days: int | None
    last_workout_at: datetime | None
    resumed_at: datetime | None
    recent_sets: int
    legacy_sets: int
    reasons: tuple[str, ...]


def legacy_observation(at, reps, effort_level, tier, muscles, p: FatigueParams):
    """Only recorded repetition dose enters AU; no guessed equipment/mass/snapshot."""
    reasons = ['legacy_history']
    rir = EFFORT_TO_RIR.get(effort_level)
    if rir is None:
        rir = DEFAULT_RIR
        reasons.append('default_effort')
    try:
        quantity = float(reps) if reps is not None and not isinstance(reps, bool) else math.nan
    except (ValueError, TypeError, OverflowError):
        quantity = math.nan
    if not math.isfinite(quantity) or quantity < 0 or not quantity.is_integer():
        return RecoveryObservation(at,None,{},tuple(muscles),'legacy',tuple(reasons+['unknown_dose']))
    internal = quantity / (1 + quantity / 30) * core.effort_factor(rir,p)
    a_sys,a_mus = p.a_split_by_tier.get(tier,p.a_split_by_tier[2])
    return RecoveryObservation(at,internal*a_sys,
        core.normalized_muscle_loads(internal*a_mus,muscles),tuple(muscles),'legacy',tuple(reasons))


def estimate_recovery(observations, now: datetime, p: FatigueParams, *,
                      projected=(), reference_at: datetime | None = None):
    reference_at = reference_at if reference_at is not None else now
    observations = sorted((o for o in observations if o.at <= reference_at),key=lambda o:o.at)
    recent = [o for o in observations if o.at >= now-timedelta(days=p.window_days)]
    times = sorted({o.at for o in observations})
    last = times[-1] if times else None
    resumed = previous = None
    for before,after in zip(times,times[1:]):
        if after-before > timedelta(days=p.window_days):
            previous,resumed = before,after
    inactive = last is not None and reference_at-last > timedelta(days=p.window_days)
    returning = resumed is not None and (reference_at.date()-resumed.date()).days < p.cold_start_days
    # During return, the previous training window remains the comparison anchor.
    # Rest continues to decay the current load; it does not erase the baseline.
    baseline_at = last if inactive else previous if returning else reference_at
    baseline = [o for o in observations if baseline_at is not None
        and baseline_at-timedelta(days=p.window_days) <= o.at <= baseline_at]
    sources = {o.source for o in recent+baseline}
    source = 'none' if not sources else next(iter(sources)) if len(sources)==1 else 'mixed'
    first = min((o.at for o in baseline),default=None)
    days = min(p.window_days,(baseline_at.date()-first.date()).days+1) if first else 0
    if days < p.cold_start_days:
        # A short return followed by another break must not erase an older,
        # already established comparison window either.
        for candidate in reversed(times):
            older = [o for o in observations
                if candidate-timedelta(days=p.window_days) <= o.at <= candidate]
            span = min(p.window_days,(candidate.date()-older[0].at.date()).days+1)
            if span >= p.cold_start_days:
                baseline_at,baseline,days = candidate,older,span
                break
        sources = {o.source for o in recent+baseline}
        source = 'none' if not sources else next(iter(sources)) if len(sources)==1 else 'mixed'
    reasons = {r for o in recent for r in o.reasons}
    # Inactive accounts must retain the provenance of the history used for comparison.
    reasons.update(r for o in baseline for r in o.reasons)
    incomplete = any(o.systemic_au is None for o in recent+baseline)
    if incomplete: reasons.add('unknown_dose')
    state = ('no_history' if not observations else 'limited_data' if incomplete else
        'inactive' if inactive else 'building_history' if days < p.cold_start_days else
        'returning' if returning else 'ready')
    if returning: reasons.add('return_after_break')
    if inactive: reasons.add('long_break')
    metadata = RecoveryHistory(state,source,days,max(0,p.cold_start_days-days),
        (now.date()-last.date()).days if inactive else
        (resumed.date()-previous.date()).days if resumed else None,
        last,resumed,len(recent),sum(o.source=='legacy' for o in recent),tuple(sorted(reasons)))

    recent += [o for o in projected if now-timedelta(days=p.window_days) <= o.at < now]

    def band(muscle=None):
        def value(o): return o.systemic_au if muscle is None else o.muscle_au.get(muscle)
        def relevant(o): return muscle is None or muscle in o.muscles
        own = [o for o in recent if relevant(o)]
        ref = [o for o in baseline if relevant(o)]
        tau = p.tau_systemic_h if muscle is None else p.tau_muscular_h
        ref_days = min(days,(baseline_at.date()-min(o.at.date() for o in ref)).days+1) if ref else 0
        events = [(o.at,value(o)) for o in own if value(o) is not None]
        reference = [(o.at,value(o)) for o in ref if value(o) is not None]
        series = [core.decay(reference,tau,baseline_at-timedelta(days=offset))
            for offset in range(ref_days-1,-1,-1)]
        result = core.readiness_z(series,p,tau_hours=tau,current_value=core.decay(events,tau,now))
        if any(value(o) is None for o in own+ref):
            result = core.Readiness(None,'unknown')
        latest = max((o.at for o in observations if relevant(o)),default=None)
        return replace(result,days_since_load=(now-latest).total_seconds()/86400 if latest else None)

    systemic = band()
    if systemic.z is None and days >= p.cold_start_days and not incomplete:
        metadata = replace(metadata,state='limited_data',
            reasons=tuple(sorted(set(metadata.reasons)|{'unusable_baseline'})))
    muscular = {m:band(m) for m in sorted({m for o in observations for m in o.muscles})}
    return metadata,systemic,muscular
