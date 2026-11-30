"""Assemble one comparison from two independent calendars."""
from datetime import date, timedelta

from api.schemas.goal_scenarios import (
    ScenarioComparisonRead, ScenarioComparisonRequest, ScenarioDay, ScenarioEta,
    ScenarioInput, ScenarioResult, ScenarioSummary,
)
from api.services.forecast_service import _DEFAULT_CAP_PCT, WEEKLY_GROWTH_CAP_PCT
from api.services.goal import simulate
from api.services.goal.scenario_calendar import build_scenario_calendar
from api.services.goal.scenario_context import ScenarioFacts
from api.services.goal.scenario_recovery import DAYS, project_scenario_recovery
from api.services.goal.service import _goal_target_e1rm
from api.services.goal.types import FutureSession
from api.services.muscle_keys import to_system_key

ETA_TAIL_DAYS = 120


def summarize_scenario(days: list[ScenarioDay], start: date, exercise_id: int | None) -> ScenarioSummary:
    end = start + timedelta(days=6)
    training = [row for row in days if start <= row.date <= end and row.kind == "training"]
    direct: dict[str, int] = {}
    for day in training:
        for row in day.exercises:
            if row.muscle:
                direct[row.muscle] = direct.get(row.muscle, 0) + row.sets
    return ScenarioSummary(start_date=start, end_date=end, sessions=len(training),
                           target_sessions=sum(any(row.exercise_id == exercise_id for row in day.exercises)
                                               for day in training),
                           working_sets=sum(row.sets for day in training for row in day.exercises),
                           minutes=round(sum(day.duration_seconds for day in training) / 60),
                           direct_sets=direct)


def future_sessions(days: list[ScenarioDay], exercise_id: int | None) -> list[FutureSession]:
    result = []
    for day in days:
        for row in day.exercises:
            if row.exercise_id == exercise_id and row.sets and row.rep_min is not None and row.rep_max is not None:
                result.append(FutureSession(
                    date=day.date, phase_effort_tier=day.effort, prescription_sets=row.sets,
                    target_rir=row.rir, rep_range=(row.rep_min, row.rep_max),
                ))
    return result


def comparable_eta_delta(a: ScenarioEta, b: ScenarioEta) -> tuple[int | None, str | None]:
    if a.calibrated is not None and b.calibrated is not None:
        return (b.calibrated - a.calibrated).days, "calibrated"
    if a.nominal is not None and b.nominal is not None:
        return (b.nominal - a.nominal).days, "nominal"
    return None, None


def estimate_scenario_eta(facts: ScenarioFacts, days: list[ScenarioDay], until: date) -> ScenarioEta:
    goal = facts.context.goal
    target = _goal_target_e1rm(goal)
    if goal.is_completed or (facts.goal_current is not None and facts.goal_current >= target):
        return ScenarioEta(reason="already_achieved")
    sessions = future_sessions([day for day in days if day.date <= until], goal.exercise_id)
    if not sessions:
        reason = ("unsupported_target" if any(row.exercise_id == goal.exercise_id
                  for day in days if day.date <= until for row in day.exercises) else "target_not_scheduled")
        return ScenarioEta(reason=reason)
    if facts.goal_progression is None:
        return ScenarioEta(reason="insufficient_history")
    cap = WEEKLY_GROWTH_CAP_PCT.get(facts.level.strip().lower(), _DEFAULT_CAP_PCT)
    result = simulate.run(facts.goal_progression, target, sessions, cap, facts.calibration)
    nominal = result.nominal_date if result.nominal_date and result.nominal_date <= until else None
    calibrated = result.calibrated_date if result.calibrated_date and result.calibrated_date <= until else None
    return ScenarioEta(nominal=nominal, calibrated=calibrated, calibration_factor=facts.calibration,
                       reason=None if nominal or calibrated else "beyond_horizon")


def compare_scenarios(facts: ScenarioFacts, request: ScenarioComparisonRequest) -> ScenarioComparisonRead:
    context = facts.context
    start = context.read.start_date
    deadline = context.goal.deadline
    anchor = deadline if deadline and deadline >= start else start
    until = date.fromordinal(min(date.max.toordinal(), anchor.toordinal() + ETA_TAIL_DAYS))
    target_id = context.goal.exercise_id
    target = next((exercise for exercise in facts.pool if exercise.id == target_id), None)
    target_muscles = [key for name in [target.main_muscle_group, *(target.secondary_muscle_groups or [])]
                      if (key := to_system_key(name))] if target is not None else []
    requested = set(request.a.focus_muscles) | set(request.b.focus_muscles)
    muscles = sorted(set(context.read.muscles) | requested | set(target_muscles))
    end = start + timedelta(days=DAYS - 1)

    def result(inputs: ScenarioInput) -> ScenarioResult:
        calendar = build_scenario_calendar(facts, inputs, until)
        days = [day for day in calendar.days if day.date <= end]
        return ScenarioResult(
            inputs=inputs, summary=summarize_scenario(days, start, target_id),
            weekly_targets=calendar.weekly_targets, issues=calendar.issues, days=days,
            eta=estimate_scenario_eta(facts, calendar.days, until),
            recovery=project_scenario_recovery(
                facts.recovery_history, days, start, facts.zone, muscles, as_of=facts.as_of,
            ),
        )

    a = result(request.a)
    b = a if request.a == request.b else result(request.b)
    delta, basis = comparable_eta_delta(a.eta, b.eta)
    return ScenarioComparisonRead(start_date=start, timezone=context.read.timezone, eta_until=until,
                                  a=a, b=b, eta_delta_days=delta, eta_delta_basis=basis)
