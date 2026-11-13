"""P1-11 adapters over the named-place P1-09 equipment resolver."""
from dataclasses import dataclass
import math
from api.schemas.exercise_tracking import TrackingLoad, EquipmentRequirement, EquipmentGroup, EquipmentItem
from api.services.gym_selection import requirements_for_gym, requirement_groups, implement_stock, _get
from api.services.load_context import reachable_plate_weights

@dataclass(frozen=True)
class Eligibility:
    allowed: bool
    reason_codes: tuple[str, ...]

def tracking_eligibility(profile, gym, setups=(), available_bands=()):
    result = requirements_for_gym(profile, gym, setups, available_bands)
    return Eligibility(result.eligible, () if result.eligible else (result.reason_code,))

def available_loads(profile, context) -> tuple[TrackingLoad, ...]:
    modes = _get(profile, 'allowed_modes', ())
    if _get(context, 'plate_loading') == 'single':
        from api.services.single_plate import single_plate_weights
        mode = 'added_weight' if 'added_weight' in modes else 'external_weight' if 'external_weight' in modes else None
        return tuple(TrackingLoad(mode=mode, weight_kg=w) for w in
                     single_plate_weights(_get(context, 'plates') or _get(context, 'discs', ()))) if mode else ()
    loads = []
    if _get(profile, 'weight_basis') == 'body_components' and 'added_weight' in modes:
        weights = set()
        for item in _get(context, 'added_loads', ()) or ():
            weight, unit = _get(item, 'weight'), _get(item, 'unit')
            if type(weight) in (int, float) and math.isfinite(weight) and weight > 0 and unit in {'kg', 'lb'}:
                kg = round(weight * (0.45359237 if unit == 'lb' else 1), 8)
                if kg > 0:
                    weights.add(kg)
        loads.extend(TrackingLoad(mode='added_weight', weight_kg=w) for w in sorted(weights))
    if _get(profile, 'weight_basis') == 'per_implement':
        codes = {_get(i, 'code') for g in requirement_groups(profile) for i in g}
        count = _get(profile, 'implement_count', 1) or 1
        weights = {weight for (code, weight), quantity in implement_stock(_get(context, 'implements', ())).items()
                   if code in codes and quantity >= count}
        return tuple(TrackingLoad(mode='external_weight', weight_kg=w) for w in sorted(weights))
    if 'assistance_kg' in modes:
        factor = 0.45359237 if _get(context, 'step_unit', 'kg') == 'lb' else 1
        loads.extend(TrackingLoad(mode='assistance_kg', assistance_kg=round(w*factor,8))
            for w in sorted(set(_get(context, 'load_values', ()))) if math.isfinite(w) and w >= 0)
    if _get(profile, 'weight_basis') == 'plates_only':
        plates = _get(context, 'plates', _get(context, 'discs', ())) or ()
        return tuple(TrackingLoad(mode='external_weight', weight_kg=w) for w in reachable_plate_weights(plates, _get(context, 'loading_sides', 1)))
    return tuple(loads)
