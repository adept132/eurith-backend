from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from statistics import median


DAY = timedelta(days=1)
PRECISION = Decimal('0.001')
VERSION = 1


def amount(value: Decimal) -> str:
    return format(value.quantize(PRECISION, rounding=ROUND_HALF_UP), 'f')


@dataclass(frozen=True)
class Targets:
    kcal: Decimal
    protein: Decimal
    fat: Decimal
    carb: Decimal

    def change_energy(self, delta: Decimal) -> 'Targets':
        return replace(self, kcal=self.kcal + delta, carb=self.carb + delta / 4)

    def wire(self) -> dict[str, str]:
        return {key: amount(getattr(self, key)) for key in ('kcal', 'protein', 'fat', 'carb')}


@dataclass(frozen=True)
class Plan:
    revision: int
    effective_date: date
    targets: Targets
    phase: str
    desired_weekly_rate_pct: Decimal
    floor_kcal: Decimal

    @property
    def floor(self) -> Decimal:
        return max(Decimal(1500), self.floor_kcal)

    @property
    def max_delta(self) -> Decimal:
        return min(Decimal(150), self.targets.kcal * Decimal('0.05'))

    def can_apply(self, target: Targets) -> bool:
        return target.kcal >= self.floor and target.carb >= 0


@dataclass(frozen=True)
class Assessment:
    reason: str
    proposal: dict | None = None


def _blocks(today: date) -> tuple[list[date], list[date]]:
    first = today - 14 * DAY
    dates = [first + i * DAY for i in range(14)]
    return dates[:7], dates[7:]


def _weekly_rate(weights: Mapping[date, Decimal]) -> Decimal | None:
    dated = sorted(weights.items())
    start = dated[0][0]
    points = [((day - start).days, value) for day, value in dated]
    reference = median(value for _, value in points)
    slope = median((end - begin) / (after - before) for i, (before, begin) in enumerate(points)
                   for after, end in points[i + 1:])
    intercept = median(value - slope * time for time, value in points)
    residuals = [abs(value - (intercept + slope * time)) for time, value in points]
    rate = slope * 700 / reference
    if (median(residuals) > reference * Decimal('0.005') or max(residuals) > reference * Decimal('0.02')
            or abs(rate) > 3):
        return None
    return rate


def _adheres(block: list[Decimal], target: Decimal) -> bool:
    average = sum(block) / len(block)
    in_range = sum(abs(day - target) <= target * Decimal('0.10') for day in block)
    return abs(average - target) <= target * Decimal('0.05') and in_range * 5 >= len(block) * 4


def adaptive_proposal(today: date, plan: Plan, diary: Mapping[date, Decimal], weights: Mapping[date, Decimal],
                      *, allocation_active: bool = False) -> Assessment:
    if allocation_active:
        return Assessment('weekly_allocation_active')
    if today - plan.effective_date < 14 * DAY:
        return Assessment('wait_for_observation')
    blocks = _blocks(today)
    observed = {day: weights[day] for block in blocks for day in block
                if day in weights and weights[day].is_finite() and weights[day] > 0}
    if any(sum(day in observed for day in block) < 4 for block in blocks):
        return Assessment('insufficient_weights')
    intake = [[diary[day] for day in block if day in diary] for block in blocks]
    if any(len(block) < 5 for block in intake):
        return Assessment('insufficient_diary')
    if any(not _adheres(block, plan.targets.kcal) for block in intake):
        return Assessment('adherence_low')
    rate = _weekly_rate(observed)
    if rate is None:
        return Assessment('unstable_weights')
    difference = plan.desired_weekly_rate_pct - rate
    if abs(difference) <= Decimal('0.10'):
        return Assessment('trend_on_target')
    cap = plan.max_delta
    if difference < 0:
        cap = min(cap, plan.targets.kcal - plan.floor, 4 * plan.targets.carb)
    cap = cap.to_integral_value(rounding=ROUND_FLOOR)
    if cap < 50:
        return Assessment('target_safety_limit')
    # A bounded response to the trend difference, with no estimate of energy per unit of body weight.
    magnitude = min(cap, max(Decimal(50), (abs(difference) * 200).to_integral_value(rounding=ROUND_HALF_UP)))
    target = plan.targets.change_energy(magnitude.copy_sign(difference))
    if not plan.can_apply(target):
        return Assessment('target_safety_limit')
    return Assessment('adjustment_available', {
        'goal_revision': plan.revision, 'current_kcal': amount(plan.targets.kcal), 'target': target.wire(),
        'effective_date': (today + DAY).isoformat(), 'observed_weekly_rate_pct': amount(rate),
        'desired_weekly_rate_pct': amount(plan.desired_weekly_rate_pct),
        'window_start': blocks[0][0].isoformat(), 'window_end': blocks[1][-1].isoformat(),
        'weight_days': len(observed), 'complete_days': sum(map(len, intake)),
    })


def weekly_proposal(today: date, plan: Plan, diary: Mapping[date, Decimal]) -> Assessment:
    if plan.phase not in ('maintain', 'loss'):
        return Assessment('weekly_phase_ineligible')
    week_start = today - today.weekday() * DAY
    remaining = 6 - today.weekday()
    if remaining == 0:
        return Assessment('week_finished')
    start = max(week_start, plan.effective_date)
    elapsed = (today - start).days + 1
    dates = [start + i * DAY for i in range(elapsed)]
    if not dates or any(day not in diary for day in dates):
        return Assessment('day_not_complete')
    target = plan.targets.kcal
    if any(diary[day] > target for day in dates[:-1]):
        return Assessment('earlier_overage')
    if diary[today] <= target:
        return Assessment('no_daily_overage')
    excess = sum(diary[day] for day in dates) - elapsed * target
    if excess <= 0:
        return Assessment('no_accumulated_overage')

    # Exact 0.001 kcal apportionment. Earliest dates receive any indivisible remainder units.
    each, remainder = divmod(int(excess / PRECISION), remaining)
    targets = []
    for offset in range(remaining):
        reduction = (each + (offset < remainder)) * PRECISION
        changed = plan.targets.change_energy(-reduction)
        if reduction > plan.max_delta or not plan.can_apply(changed):
            return Assessment('weekly_limits')
        targets.append({'date': (today + (offset + 1) * DAY).isoformat(), **changed.wire()})
    return Assessment('adjustment_available', {
        'goal_revision': plan.revision, 'week_start': week_start.isoformat(), 'excess_kcal': amount(excess),
        'targets': targets,
    })
