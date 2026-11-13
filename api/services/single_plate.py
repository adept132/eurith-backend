"""Physical individual disc denominations, independent of quantities and sides."""
from decimal import Decimal
import math


def single_plate_weights(plates=()) -> tuple[float, ...]:
    result = set()
    for plate in plates or ():
        weight, count, unit = plate.get('weight'), plate.get('count'), plate.get('unit', 'kg')
        if (not isinstance(weight, (int, float, Decimal)) or isinstance(weight, bool)
                or not math.isfinite(weight) or weight <= 0 or type(count) is not int or count <= 0
                or unit not in ('kg', 'lb')):
            continue
        result.add(round(float(weight) * (0.45359237 if unit == 'lb' else 1), 8))
    return tuple(sorted(result))


def round_single_plate_weight(weight, plates, prefer_down=False):
    values = single_plate_weights(plates)
    if not values or not math.isfinite(weight):
        return None
    if prefer_down:
        return next((value for value in reversed(values) if value <= weight), None)
    return min(values, key=lambda value: (abs(value - weight), -value))
