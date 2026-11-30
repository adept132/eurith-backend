"""Sample both forecasts on the same local dates and reference history."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from api.schemas.goal_scenarios import RecoveryDay, RecoverySample, RecoveryValue, ScenarioDay
from api.services.fatigue import core
from api.services.fatigue.params import DEFAULT_PARAMS
from api.services.fatigue.recovery import RecoveryObservation, estimate_recovery
from api.services.volume.measure import contribution

DAYS = 14
SAMPLE_TIME = time(8)
ASSUMED_WORKOUT_TIME = time(18)


def planned_observations(day: ScenarioDay, at: datetime) -> list[RecoveryObservation]:
    observations = []
    for exercise in day.exercises:
        muscles = {key: value.effective for key, value in contribution(
            exercise.muscle, exercise.secondary_muscles, 1,
        ).items()}
        quantity = exercise.rep_max
        if quantity is None:
            observations.append(RecoveryObservation(at, None, {}, tuple(muscles),
                                                    "planned", ("unknown_dose",)))
            continue
        internal = (exercise.sets * quantity / (1 + quantity / 30)
                    * core.effort_factor(exercise.rir, DEFAULT_PARAMS))
        systemic, muscular = DEFAULT_PARAMS.a_split_by_tier.get(
            exercise.fatigue_tier, DEFAULT_PARAMS.a_split_by_tier[2],
        )
        observations.append(RecoveryObservation(
            at, internal * systemic, core.normalized_muscle_loads(internal * muscular, muscles),
            tuple(muscles), "planned",
        ))
    return observations


def project_scenario_recovery(
    history: list[RecoveryObservation], days: list[ScenarioDay], start: date,
    zone: ZoneInfo, muscles: list[str], *, as_of: datetime | None = None,
) -> list[RecoveryDay]:
    reference = as_of or datetime.combine(start, SAMPLE_TIME, zone)
    sessions = {row.date: row for row in days if row.kind == "training"}
    projected: list[RecoveryObservation] = []
    result = []

    def sample(at: datetime) -> RecoverySample:
        _, systemic, muscular = estimate_recovery(
            history, at, DEFAULT_PARAMS, projected=projected, reference_at=reference,
        )

        def value(state, muscle: str | None) -> RecoveryValue:
            if state is not None and state.band != "unknown":
                return RecoveryValue(band=state.band)
            missing_dose = any(
                at - timedelta(days=DEFAULT_PARAMS.window_days) <= row.at < at
                and (row.systemic_au is None if muscle is None
                     else muscle in row.muscles and muscle not in row.muscle_au)
                for row in projected
            )
            return RecoveryValue(reason="unknown_dose" if missing_dose else "insufficient_history")

        return RecoverySample(systemic=value(systemic, None),
                              muscles={key: value(muscular.get(key), key) for key in muscles})

    for offset in range(DAYS):
        day = start + timedelta(days=offset)
        row = sessions.get(day)
        sampled_at = datetime.combine(day, SAMPLE_TIME, zone)
        if row is None:
            result.append(RecoveryDay(date=day, sampled_at=sampled_at, **sample(sampled_at).model_dump()))
            continue
        assumed = row.scheduled_time is None
        workout_at = datetime.combine(day, row.scheduled_time or ASSUMED_WORKOUT_TIME, zone)
        before = None if assumed else sample(workout_at)
        projected.extend(planned_observations(row, workout_at))
        result.append(RecoveryDay(
            date=day, sampled_at=sampled_at, workout_at=workout_at,
            time_assumed=assumed, pre_workout=before, **sample(sampled_at).model_dump(),
        ))
    return result
