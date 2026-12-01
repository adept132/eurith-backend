from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.adjustment_models import NutritionAdjustmentDecision
from api.nutrition.adjustment_service import active_goal_on, applicable_weekly_targets, known_decimal
from api.nutrition.adjustments import amount
from api.nutrition.ledger import KINDS
from api.nutrition.models import NutritionDay, NutritionGoalRevision, NutritionMeal, NutritionMealLine, NutritionState
from api.services.models import WorkoutSession


WINDOW_DAYS = 7
TOLERANCE_PERCENT = 10
TOLERANCE = Decimal(TOLERANCE_PERCENT) / 100


async def finished_workout_days(db: AsyncSession, owner: int, start: date, end: date, zone: ZoneInfo) -> set[date]:
    timestamps = await db.scalars(select(WorkoutSession.started_at).where(
        WorkoutSession.app_user_id == owner,
        WorkoutSession.status == 'finished',
        WorkoutSession.started_at >= datetime.combine(start, time.min, zone),
        WorkoutSession.started_at < datetime.combine(end + timedelta(days=1), time.min, zone),
    ))
    return {started_at.astimezone(zone).date() for started_at in timestamps}


async def diary_days(db: AsyncSession, owner: int, start: date, end: date
                     ) -> tuple[set[date], dict[date, dict[str, Decimal | None]]]:
    complete = set(await db.scalars(select(NutritionDay.diary_date).where(
        NutritionDay.app_user_id == owner, NutritionDay.diary_date.between(start, end), NutritionDay.status == 'complete',
    )))
    rows = await db.execute(select(NutritionMeal.diary_date, NutritionMealLine.snapshot).join(
        NutritionMealLine,
        (NutritionMealLine.app_user_id == NutritionMeal.app_user_id) & (NutritionMealLine.meal_id == NutritionMeal.id),
    ).where(NutritionMeal.app_user_id == owner, NutritionMeal.deleted.is_(False),
            NutritionMeal.diary_date.between(start, end)))
    totals: dict[date, dict[str, Decimal | None]] = defaultdict(lambda: dict.fromkeys(KINDS, Decimal(0)))
    for day, snapshot in rows:
        amounts = snapshot.get('actual')
        day_totals = totals[day]
        for nutrient in KINDS:
            value = known_decimal(amounts.get(nutrient)) if isinstance(amounts, dict) else None
            previous = day_totals[nutrient]
            day_totals[nutrient] = previous + value if previous is not None and value is not None and value >= 0 else None
    return complete, totals


async def daily_targets(db: AsyncSession, state: NutritionState, dates: list[date]) -> dict[date, dict[str, Decimal]]:
    start, end = dates[0], dates[-1]
    goals = list(await db.scalars(select(NutritionGoalRevision).where(
        NutritionGoalRevision.app_user_id == state.app_user_id, NutritionGoalRevision.effective_date <= end,
    ).order_by(NutritionGoalRevision.effective_date.desc(), NutritionGoalRevision.revision.desc())))
    earliest_scope = date.fromordinal(max(1, start.toordinal() - 6))
    decisions = await db.scalars(select(NutritionAdjustmentDecision).where(
        NutritionAdjustmentDecision.app_user_id == state.app_user_id,
        NutritionAdjustmentDecision.epoch == state.epoch,
        NutritionAdjustmentDecision.kind == 'weekly',
        NutritionAdjustmentDecision.accepted.is_(True),
        NutritionAdjustmentDecision.scope_date.between(earliest_scope, end),
    ).order_by(NutritionAdjustmentDecision.decided_at.desc(), NutritionAdjustmentDecision.proposal_id))
    allocations = {}
    for decision in decisions:
        for day, targets in applicable_weekly_targets(decision, goals):
            if start <= day <= end:
                allocations.setdefault(day, targets)

    targets_by_date = {}
    for day in dates:
        if day in allocations:
            targets_by_date[day] = {nutrient: Decimal(allocations[day][nutrient]) for nutrient in KINDS}
        elif (goal := active_goal_on(goals, day)) is not None:
            targets_by_date[day] = {nutrient: getattr(goal, nutrient) for nutrient in KINDS}
    return targets_by_date


def summarize(dates: list[date], complete: set[date], totals: dict[date, dict[str, Decimal | None]],
              targets_by_date: dict[date, dict[str, Decimal]]) -> dict:
    status = Counter('complete' if day in complete else 'partial' if day in totals else 'empty' for day in dates)
    nutrients = {}
    for nutrient in KINDS:
        known = {day: totals[day][nutrient] for day in dates
                 if day in complete and day in totals and totals[day][nutrient] is not None}
        assessed = [(value, targets_by_date[day][nutrient]) for day, value in known.items() if day in targets_by_date]
        within_range = sum(abs(value - target) <= target * TOLERANCE for value, target in assessed)
        nutrients[nutrient] = {
            'average': amount(sum(known.values()) / len(known)) if known else None,
            'average_days': len(known),
            'within_range': within_range,
            'assessed_days': len(assessed),
        }
    return {
        'dates': [day.isoformat() for day in dates],
        'days': {key: status[key] for key in ('complete', 'partial', 'empty')},
        'nutrients': nutrients,
    }


async def build_report(db: AsyncSession, state: NutritionState, end: date, zone: ZoneInfo) -> dict:
    start = end - timedelta(days=WINDOW_DAYS - 1)
    dates = [start + timedelta(days=offset) for offset in range(WINDOW_DAYS)]
    training = await finished_workout_days(db, state.app_user_id, start, end, zone)
    complete, totals = await diary_days(db, state.app_user_id, start, end)
    targets = await daily_targets(db, state, dates)
    return {
        'start_date': start.isoformat(),
        'end_date': end.isoformat(),
        'timezone': zone.key,
        'tolerance_percent': TOLERANCE_PERCENT,
        'with_workout': summarize([day for day in dates if day in training], complete, totals, targets),
        'without_recorded_workout': summarize([day for day in dates if day not in training], complete, totals, targets),
    }
