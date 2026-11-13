"""No I/O or legacy-engine mutation: replay saved assignments per working position."""
import json
from uuid import UUID
from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingResult, TrackingTarget
from api.services.exercise_tracking.compatibility import (
    recommendation_key, recommendation_compatible, compare_tracking_load,
)
from api.services.exercise_tracking.dose import evaluate_goal
from api.services.exercise_tracking.equipment import available_loads
from api.services.progression.metrics import effort_to_rir
from .metric_types import MetricContext, MetricPrescription, MetricSetRecommendation


def _load_key(load):
    b = load.band
    return [load.mode, load.weight_kg, load.assistance_kg,
            [str(b.set_id), str(b.band_id), b.order_revision, b.position] if b else None]


def _fingerprint(target):
    return [str(target.assignment_id), target.metric, target.value,
            _load_key(target.load), target.target_rir]


def _assignment_id(target, value, load):
    """Portable deterministic 128-bit identity, not a security token.

    Four independent FNV-1a lanes over the old assignment and new prescription.
    The same suggestion keeps its identity across offline/server recalculation.
    """
    payload = json.dumps([str(target.assignment_id), target.metric, format(value, '.12g'),
                          _load_key(load), target.target_rir], separators=(',', ':'), ensure_ascii=True)
    # Numeric fields in the key have identical integer formatting in JS/Python.
    payload = payload.replace('.0,', ',').replace('.0]', ']')
    lanes = []
    for seed in (2166136261, 2166136262, 2166136263, 2166136264):
        h = seed
        for char in payload:
            h = ((h ^ ord(char)) * 16777619) & 0xffffffff
        lanes.append(f'{h:08x}')
    raw = ''.join(lanes)
    return UUID(raw[:12] + '4' + raw[13:16] + '8' + raw[17:])


def plan_metric_positions(ctx: MetricContext) -> MetricPrescription:
    orders = {(o.set_id, o.revision): o.band_ids for o in ctx.orders}
    single_plate = ctx.equipment.inventory.get('plate_loading') == 'single'
    loads = tuple(l for l in (*( () if single_plate else ctx.equipment.loads), *available_loads(ctx.profile, ctx.equipment.inventory))
                  if l.mode in ctx.profile.allowed_modes)

    def available(load):
        if single_plate and load.mode in ('external_weight', 'added_weight'):
            return any(l.mode == load.mode and l.weight_kg == load.weight_kg for l in loads)
        return load.band is None or any(
            l.band and l.band.band_id == load.band.band_id and l.band.set_id == load.band.set_id
            for l in loads
        )

    def position(ordinal):
        facts = sorted((f for f in ctx.history if f.working_ordinal == ordinal and not f.anomalous), key=lambda f: f.at)
        context_probe = TrackingSetSnapshot(schema_version=1, profile=ctx.profile,
                                            equipment_context=ctx.equipment.context,
                                            result=TrackingResult(state='pending'))
        candidates = [f for f in facts if recommendation_key(f.snapshot) == recommendation_key(context_probe)]
        target = ctx.retained_targets.get(ordinal)
        if target is None:
            target = next((f.snapshot.target for f in reversed(candidates)
                           if f.snapshot.target is not None and available(f.snapshot.target.load)
                           and recommendation_compatible(f.snapshot, context_probe.model_copy(
                               update={'target': f.snapshot.target}), orders)), None)

        def answer(t, reason, misses=0):
            return MetricSetRecommendation(working_ordinal=ordinal, target=t, reason_code=reason, misses=misses)

        if target is None:
            had_target = any(f.snapshot.target is not None for f in candidates)
            return answer(None, 'context_changed' if facts and (not candidates or had_target) else 'no_basis')
        probe = TrackingSetSnapshot(schema_version=1, profile=ctx.profile, equipment_context=ctx.equipment.context,
                                    target=target, result=TrackingResult(state='pending'))
        compatible = [f for f in candidates if recommendation_compatible(f.snapshot, probe, orders)]
        # A retained manual assignment is an explicit basis; range defaults are not.
        if not compatible and ordinal not in ctx.retained_targets:
            return answer(None, 'context_changed' if facts else 'no_basis')
        if not available(target.load):
            return answer(None, 'context_changed')
        misses, reason, direction = 0, 'no_available_step', 0
        for fact in candidates:
            s = fact.snapshot
            if s.target is None:
                continue
            # Unavailable/foreign equipment does not replace this physical basis.
            if s.target is not None and (not available(s.target.load) or
                    compare_tracking_load(s.target.load, target.load, orders) == 'incomparable'):
                continue
            if _fingerprint(s.target) != _fingerprint(target):
                misses, reason, direction = 0, 'no_available_step', 0
                continue
            if s.result.state != 'performed':
                continue
            if not recommendation_compatible(s, probe, orders):
                if misses < 2:
                    reason, direction = 'context_changed', 0
                continue
            goal = evaluate_goal(s)
            if goal.status == 'unknown':
                if goal.reason_code == 'load_mismatch' and misses < 2:
                    reason, direction = 'context_changed', 0
                continue
            if goal.status == 'met':
                misses = 0
                if effort_to_rir(s.result.effort_level) < s.target.target_rir:
                    reason, direction = 'effort_exceeded', 0
                else:
                    direction = 1
            else:
                misses += 1
                reason, direction = 'first_miss', 0
                if misses >= 2:
                    # Keep the threshold latched until this assignment changes or succeeds.
                    misses, direction = 2, -1
        if not direction:
            return answer(target, reason, misses)
        r = ctx.range
        value, load = target.value, target.load
        if value < r.minimum or (r.maximum is not None and value > r.maximum):
            return answer(target, 'context_changed')
        if direction > 0 and (r.maximum is None or value < r.maximum):
            value, reason = min(value + r.increment, r.maximum) if r.maximum is not None else value + r.increment, 'dose_up'
        elif direction < 0 and value > r.minimum:
            value, reason = max(value - r.increment, r.minimum), 'dose_down'
        else:
            relation = 'harder' if direction > 0 else 'easier'
            scale = [l for l in loads if not (load.band and l.band and l.band.set_id != load.band.set_id)]
            options = [l for l in scale if compare_tracking_load(l, load, orders) == relation]
            # An unknown/reordered scale cannot be skipped by jumping straight to BW.
            if any(compare_tracking_load(l, load, orders) == 'incomparable' for l in scale):
                return answer(target, 'no_available_step')
            if not options:
                return answer(target, 'no_available_step')
            if any(compare_tracking_load(a, b, orders) == 'incomparable'
                   for i, a in enumerate(options) for b in options[i + 1:]):
                return answer(target, 'no_available_step')
            chosen = options[0]
            for option in options[1:]:
                if compare_tracking_load(option, chosen, orders) == ('easier' if direction > 0 else 'harder'):
                    chosen = option
            load, value, reason = chosen, r.minimum, 'load_up' if direction > 0 else 'load_down'
        updated = TrackingTarget(assignment_id=_assignment_id(target, value, load), metric=target.metric,
                                 value=value, load=load, target_rir=target.target_rir)
        return answer(updated, reason)

    sets = tuple(position(o) for o in ctx.working_ordinals)
    return MetricPrescription(sets=sets, reason_code=sets[0].reason_code if sets else 'no_basis',
                              range=ctx.range, target_rir=ctx.target_rir)
