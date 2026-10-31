"""Regional C exposure only. Never a physical force, AU, EF or readiness score."""
from dataclasses import dataclass
from datetime import datetime
from math import exp, isfinite
from uuid import UUID
from api.schemas.exercise_tracking import P111_FATIGUE_MODEL_VERSION, RegionalProfile, TrackingSetSnapshot
from api.schemas.analytics_context import BodyMassSnapshot, SetLoadSnapshot
from api.services.exercise_tracking.dose import resolve_dose
from .params import RegionalParams, DEFAULT_REGIONAL_PARAMS

REGIONS = ('shoulder','elbow','wrist','spine','hip','knee','ankle')


@dataclass(frozen=True)
class RegionalReference:
    value_kg: float
    source: str
    observed_at: datetime
    source_set_uuid: UUID | None
    model_version: str
    physical_key: str

    def __post_init__(self):
        if not isfinite(self.value_kg) or self.value_kg <= 0:
            raise ValueError('Reference must be positive and finite')
        if self.observed_at.tzinfo is None:
            raise ValueError('Reference date must be timezone aware')


@dataclass(frozen=True)
class RegionalObservation:
    region: str
    value_cu: float | None
    lower_cu: float | None
    upper_cu: float | None
    intensity_known: bool
    profile_known: bool
    dose_source: str
    reference_source: str | None
    model_version: str = P111_FATIGUE_MODEL_VERSION
    scale: str = 'unavailable'
    upper_open: bool = False


def reference_load_kg(snapshot: TrackingSetSnapshot, body_mass: BodyMassSnapshot | None,
                      *, load_context: SetLoadSnapshot | dict | None = None) -> float | None:
    """Known C accounting numerator for reference candidates, never target kg.

    Caller uses the same immutable/date-valid mass and context as regional_impulse.
    Zero plates is a valid numerator, but is not a positive reference candidate.
    """
    p, load = snapshot.profile, snapshot.result.load
    if snapshot.result.state != 'performed' or load is None or load.mode in ('band_assistance','band_resistance'):
        return None
    if p.weight_basis == 'body_components':
        context = load_context.model_dump() if isinstance(load_context,SetLoadSnapshot) else (load_context or {})
        supported = (context.get('schema_version') == 1 and context.get('model') == 'bodyweight'
                     and context.get('input_basis') == 'body_components')
        if body_mass is None or not supported:
            return None
        weight = body_mass.weight_kg + (load.weight_kg or 0) - (load.assistance_kg or 0)
        return weight if weight > 0 else None
    elif (load.mode == 'external_weight' and
          (p.metric == 'steps' or (p.metric == 'seconds' and p.execution_kind == 'static')) and
          p.weight_basis in ('total','per_implement','plates_only')):
        return load.weight_kg * (p.implement_count if p.weight_basis == 'per_implement' else 1)
    return None


def _intensity(snapshot, reference, body_mass, params, observed_at, load_context):
    p, load = snapshot.profile, snapshot.result.load
    weight = reference_load_kg(snapshot,body_mass,load_context=load_context)
    fullbody = p.weight_basis == 'body_components'
    if weight is None:
        # Nonpositive supported fullbody accounting is incompatible, not C_std.
        if fullbody and body_mass is not None and load is not None and load.mode not in ('band_assistance','band_resistance'):
            context=load_context.model_dump() if isinstance(load_context,SetLoadSnapshot) else (load_context or {})
            if (context.get('schema_version') == 1 and context.get('model') == 'bodyweight'
                    and context.get('input_basis') == 'body_components'):
                return None,False,'unavailable',None
        return 1., False, 'standard_exposure', None
    usable = (reference is not None and reference.model_version == params.model_version
              and reference.physical_key == snapshot.equipment_context.physical_key)
    if usable and reference.source == 'first_observation':
        usable = observed_at is not None and observed_at >= reference.observed_at
    if not usable:
        return None, False, 'unavailable', None
    ell = weight/reference.value_kg if fullbody else (1-params.rho)+params.rho*weight/reference.value_kg
    return ell, True, 'normalized', reference.source


def regional_impulse(snapshot: TrackingSetSnapshot, profile: RegionalProfile | None,
                     reference: RegionalReference | None, body_mass: BodyMassSnapshot | None,
                     params: RegionalParams = DEFAULT_REGIONAL_PARAMS, *,
                     observed_at: datetime | None = None,
                     load_context: SetLoadSnapshot | dict | None = None) -> tuple[RegionalObservation,...]:
    """One admitted normal root, using immutable same-set context and historical mass.

    Caller enforces owner/date/anomaly/working admission and mass measurement date
    against the workout's local date. No journal or current catalog is read here.
    First-observation references need observed_at; no retrospective normalization.
    A known profile treats omitted regions as explicit zero. Unknown profiles are
    unknown in every region. Missing intensity can have a distinct C_std scale.
    """
    if not 0 <= params.rho <= 1 or params.k_f <= 0 or params.tau_h <= 0:
        raise ValueError('Invalid regional parameters')
    dose = resolve_dose(snapshot)
    if dose.source == 'not_performed':
        return ()
    profile = profile or snapshot.profile.regional_profile
    if set(profile.regions) - set(REGIONS):
        raise ValueError('Unknown regional profile identifier')
    ell, known, scale, source = _intensity(snapshot, reference, body_mass, params, observed_at, load_context)
    denominator = 10 if snapshot.profile.metric == 'reps' else 30
    output = []
    for region in REGIONS:
        q = profile.regions.get(region,0) if profile.known else None
        # Known nonparticipation is zero even when dose/intensity are unavailable.
        factor = 0 if q == 0 else (q*params.k_f*ell/denominator if q is not None and ell is not None else None)
        def scaled(value):
            return 0. if factor == 0 else (value*factor if value is not None and factor is not None else None)
        output.append(RegionalObservation(region, scaled(dose.value),scaled(dose.lower),scaled(dose.upper),
            known,profile.known,dose.source,source,params.model_version,scale,
            dose.value is None and dose.upper is not None and factor != 0))
    return tuple(output)


def aggregate_regional(events, now: datetime, params: RegionalParams = DEFAULT_REGIONAL_PARAMS,
                       *, lower_bound: datetime | None = None) -> tuple[RegionalObservation,...]:
    """Decay independent regional observations; retain unknown point/bounds/scale.

    No regions are added together. Future/out-of-window events never contribute.
    Mixed standard and normalized exposure is explicitly marked mixed, so callers
    cannot present it as a complete quantitatively comparable intensity series.
    """
    groups = {}
    for at, observation in events:
        if at > now or (lower_bound is not None and at < lower_bound):
            continue
        if observation.model_version != params.model_version:
            raise ValueError('Incompatible regional model versions')
        groups.setdefault(observation.region,[]).append((observation, exp(-(now-at).total_seconds()/3600/params.tau_h)))
    result=[]
    for region, values in groups.items():
        def total(field):
            items=[(getattr(o,field),factor) for o,factor in values]
            return None if any(v is None for v,_ in items) else sum(v*f for v,f in items)
        sources={o.reference_source for o,_ in values}
        scales={o.scale for o,_ in values}
        doses={o.dose_source for o,_ in values}
        result.append(RegionalObservation(region,total('value_cu'),total('lower_cu'),total('upper_cu'),
            all(o.intensity_known for o,_ in values),all(o.profile_known for o,_ in values),
            next(iter(doses)) if len(doses)==1 else 'mixed',next(iter(sources)) if len(sources)==1 else 'mixed',
            params.model_version,next(iter(scales)) if len(scales)==1 else 'mixed',any(o.upper_open for o,_ in values)))
    return tuple(result)
