"""Pure equipment and setup eligibility for exercises in a named gym."""

from dataclasses import dataclass
from typing import Any, Iterable

from api.services import equipment


_MACHINE_EQUIPMENT = {equipment.BLOCK_MACHINE, equipment.FREE_MACHINE}
_MODE_ORDER = {"stack": 0, "plate_loaded": 1}


@dataclass(frozen=True)
class GymEligibility:
    eligible: bool
    reason_code: str
    selected_mode: str | None = None
    setup_id: Any | None = None


def _get(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _codes(items: Iterable[str] | None) -> set[str]:
    if isinstance(items, str):
        items = [items]
    return {
        equipment.normalize_equipment(item) or str(item).strip().lower()
        for item in (items or []) if item and str(item).strip()
    }


def eligible_for_gym(exercise: Any, gym_inventory: Any,
                     exercise_setups: Iterable[Any], allowed_modes: Iterable[str], available_bands=()) -> GymEligibility:
    """Decide whether one exercise can be performed using this gym's equipment.

    Machine categories in the catalog are alternate loading modes. A named gym
    requires an active exercise-specific setup for either mode; broad inventory
    categories alone never establish machine availability.
    """
    exercise_setups = tuple(exercise_setups)
    profile = _get(exercise, 'tracking_profile')
    if profile is not None:
        result = requirements_for_gym(profile, gym_inventory, exercise_setups, available_bands)
        if not result.eligible:
            return result
        # Preserve P1-09 exercise-specific machine/setup selection below.
    required = _codes(_get(exercise, "equipment_needed"))
    if profile is not None:
        assisted = 'assisted_machine' in required
        required = required & _MACHINE_EQUIPMENT
        if assisted:
            required.add(equipment.BLOCK_MACHINE)
    if not required:
        required = {equipment.BODYWEIGHT}
    available = _codes(_get(gym_inventory, "equipment", gym_inventory))
    available.add(equipment.BODYWEIGHT)
    if required - _MACHINE_EQUIPMENT - available:
        return GymEligibility(False, "missing_equipment")
    if not required & _MACHINE_EQUIPMENT:
        return GymEligibility(True, "eligible")

    source = _get(exercise, "exercise_source")
    if source is None:
        source = "user" if _get(exercise, "app_user_id") is not None else "global"
    gym_id = _get(gym_inventory, "id")
    setups = [
        row for row in exercise_setups
        if _get(row, "gym_id") == gym_id
        and _get(row, "exercise_source") == source
        and _get(row, "exercise_id") == _get(exercise, "id")
        and _get(row, "deleted_at") is None
        and _get(row, "is_available") is True
        and _get(row, "load_mode") in _MODE_ORDER
    ]
    if not setups:
        return GymEligibility(False, "no_machine_setup")
    allowed = set(allowed_modes or ())
    candidates = [row for row in setups if _get(row, "load_mode") in allowed]
    if not candidates:
        return GymEligibility(False, "no_allowed_variant")
    selected = min(candidates, key=lambda row: (
        not _get(row, "is_preferred", False),
        _MODE_ORDER[_get(row, "load_mode")],
        str(_get(row, "id")),
    ))
    return GymEligibility(True, "eligible", _get(selected, "load_mode"), _get(selected, "id"))


def requirement_groups(profile: Any) -> list[list[Any]]:
    required = _get(profile, 'equipment_requirements', ())
    if isinstance(required, (list, tuple)):
        return [[{'code': code, 'count': _get(profile, 'implement_count', 1) or 1
                  if code in ('dumbbell', 'kettlebell') else 1}] for code in required]
    return [list(_get(group, 'any_of', ())) for group in _get(required, 'all_of', ())]


def requirements_for_gym(profile: Any, gym: Any, setups=(), bands=()) -> GymEligibility:
    """Complete kits share P1-09 normalization; unknown codes fail closed."""
    available = _codes(_get(gym, 'equipment', ()))
    counts = _get(gym, 'equipment_counts', {}) or {}
    stocks = implement_stock(_get(gym, 'implements', ()) or ())
    def satisfied(item):
        raw, count = _get(item, 'code'), _get(item, 'count', 1)
        code = equipment.normalize_equipment(raw)
        if code is None:
            return False
        if code == 'band':
            return any(_get(s, 'deleted_at') is None and any(_get(b, 'deleted_at') is None for b in _get(s, 'bands', ())) for s in bands)
        if code == 'bodyweight':
            return True
        if gym is None:
            return False
        if code in _MACHINE_EQUIPMENT:
            mode = 'stack' if code == 'block_machine' else 'plate_loaded'
            return any(_get(s, 'gym_id') == _get(gym, 'id') and _get(s, 'is_available') is True
                       and _get(s, 'deleted_at') is None and _get(s, 'load_mode') == mode for s in setups)
        stock_count = max((count for (stock_code, _), count in stocks.items() if stock_code == code), default=0)
        quantity = counts.get(code, 1 if code in available else 0)
        if max(quantity, stock_count) >= count:
            return True
        return False
    for group in requirement_groups(profile):
        if not group or not any(satisfied(item) for item in group):
            unknown = any(equipment.normalize_equipment(_get(item, 'code')) is None for item in group)
            return GymEligibility(False, 'unknown_equipment' if unknown else 'missing_equipment')
    return GymEligibility(True, 'eligible')


def implement_stock(stocks):
    """Combine duplicate stock rows only within one code and physical kg weight."""
    result = {}
    for stock in stocks:
        code, weight, count, unit = (_get(stock, k) for k in ('code','weight','count','unit'))
        if code not in ('dumbbell','kettlebell') or unit not in ('kg','lb') or type(count) is not int or count < 0:
            continue
        if not isinstance(weight, (int,float)) or isinstance(weight, bool) or not 0 < weight < float('inf'):
            continue
        key = (code, round(weight * (0.45359237 if unit == 'lb' else 1), 8))
        result[key] = result.get(key, 0) + count
    return result
