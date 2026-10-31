"""P1-11 A/B observations. No catalog lookup and no conversion between currencies."""
from dataclasses import dataclass
from typing import Mapping, Literal

from api.schemas.analytics_context import BodyMassSnapshot, SetLoadSnapshot
from api.schemas.exercise_tracking import TrackingSetSnapshot, P111_FATIGUE_MODEL_VERSION
from api.services.exercise_tracking.dose import resolve_dose
from api.services.progression.params import EFFORT_TO_RIR
from .core import effort_factor, normalized_muscle_loads
from .params import DEFAULT_PARAMS, FatigueParams


@dataclass(frozen=True)
class MechanicalCoverage:
    eligible: int
    total: int


@dataclass(frozen=True)
class MechanicalObservation:
    value: float | None
    status: Literal['complete', 'partial', 'unavailable', 'no_history']
    reason_codes: tuple[str, ...]
    coverage: MechanicalCoverage


@dataclass(frozen=True)
class TrackingFatigueQuality:
    dose_source: str
    effort_source: str | None
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class TrackingFatigueImpulse:
    systemic_au: float | None
    muscle_au: Mapping[str, float]
    mechanical: MechanicalObservation
    quality: TrackingFatigueQuality
    model_version: str = P111_FATIGUE_MODEL_VERSION


def aggregate_mechanical(observations) -> MechanicalObservation:
    """Coverage counts admitted observations, never a fraction of physical forces."""
    observations = list(observations)
    eligible = sum(o.coverage.eligible for o in observations)
    total = sum(o.coverage.total for o in observations)
    status = ('no_history' if total == 0 else 'unavailable' if eligible == 0
              else 'complete' if eligible == total else 'partial')
    reasons = tuple(sorted({r for o in observations for r in o.reason_codes}))
    value = sum(o.value for o in observations if o.value is not None) if eligible else None
    return MechanicalObservation(value, status, reasons, MechanicalCoverage(eligible, total))


def _mechanical(snapshot, body_mass, dose, p, load_context):
    def unavailable(reason):
        return MechanicalObservation(None, 'unavailable', (reason,), MechanicalCoverage(0, 1))
    profile, load = snapshot.profile, snapshot.result.load
    if profile.metric != 'reps': return unavailable('unsupported_metric')
    if dose.value is None: return unavailable('unknown_dose')
    if dose.value > 60: return unavailable('reps_above_supported_range')
    if load is None: return unavailable('unknown_load')
    if load.mode in {'band_assistance', 'band_resistance'}: return unavailable('elastic_load_unknown')
    if load.mode == 'external_weight':
        if profile.weight_basis != 'total': return unavailable('unsupported_weight_basis')
        weight = load.weight_kg
    elif profile.weight_basis == 'body_components':
        context = load_context.model_dump() if isinstance(load_context, SetLoadSnapshot) else (load_context or {})
        if (context.get('schema_version') != 1 or context.get('model') != 'bodyweight'
                or context.get('input_basis') != 'body_components'):
            return unavailable('unsupported_bodyweight_model')
        if body_mass is None: return unavailable('unknown_body_mass')
        weight = body_mass.weight_kg + (load.weight_kg or 0) - (load.assistance_kg or 0)
    else: return unavailable('unsupported_bodyweight_model')
    if weight is None or weight <= 0: return unavailable('nonpositive_accounting_mass')
    value = weight * dose.value / (1 + dose.value / 30) ** p.q
    return MechanicalObservation(value, 'complete', (), MechanicalCoverage(1, 1))


def tracking_impulse(snapshot: TrackingSetSnapshot, body_mass: BodyMassSnapshot | None,
                     tier: int, muscles: Mapping[str, float],
                     params: FatigueParams = DEFAULT_PARAMS, *,
                     load_context: SetLoadSnapshot | dict | None = None) -> TrackingFatigueImpulse:
    """One admitted normal root; callers filter warmup/drop/anomaly/parent first.

    ``load_context`` must be the immutable analytics_load_snapshot of this same
    physical set, never current exercise defaults. The only full-body model
    accepted is the existing explicit bodyweight/body_components model.
    ``muscles`` is the de-duplicated shared working-volume contribution (1/.5).
    Unknown repetition quantity is None, whereas a recorded zero stays zero.
    """
    dose = resolve_dose(snapshot)
    quality = TrackingFatigueQuality(dose.source, snapshot.result.effort_source)
    if dose.source == 'not_performed':
        return TrackingFatigueImpulse(None, {}, MechanicalObservation(
            None, 'no_history', (), MechanicalCoverage(0, 0)), quality)
    rir = EFFORT_TO_RIR[snapshot.result.effort_level]
    if snapshot.profile.metric == 'reps':
        internal = (dose.value / (1 + dose.value / 30) * effort_factor(rir, params)
                    if dose.value is not None else None)
    else:
        internal = 7.5 * effort_factor(rir, params)
    mechanical = _mechanical(snapshot, body_mass, dose, params, load_context)
    if internal is None:
        return TrackingFatigueImpulse(None, {}, mechanical,
            TrackingFatigueQuality(dose.source, snapshot.result.effort_source, ('unknown_dose',)))
    a_sys, a_mus = params.a_split_by_tier.get(tier, params.a_split_by_tier[2])
    return TrackingFatigueImpulse(internal * a_sys,
        normalized_muscle_loads(internal * a_mus, muscles), mechanical, quality)
