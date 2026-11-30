"""Materialize each scenario's own split without creating calendar rows."""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

from api.schemas.goal_scenarios import ScenarioDay, ScenarioExercise, ScenarioInput, ScenarioIssue
from api.services.exercise_selection_engine import SelectionConfig
from api.services.goal import params
from api.services.goal.scenario_context import ScenarioFacts, day_muscles
from api.services.muscle_keys import to_system_key
from api.services.periodization.position import position
from api.services.plan_generator_service import build_day
from api.services.resolvers import DayTacticalType, StrategicEffortTier, resolve_rep_range, resolve_rir
from api.services.structure.microcycle_profiles import SlotView, build_days_mapping
from api.services.volume.measure import contribution
from api.services.volume_service import split_cycle_targets


@dataclass(frozen=True)
class ScenarioCalendar:
    days: list[ScenarioDay]
    weekly_targets: dict[str, int]
    issues: list[ScenarioIssue]


def distribute_budget(
    scenario: ScenarioInput, profile_targets: dict, available: set[str],
) -> tuple[dict[str, int], list[ScenarioIssue]]:
    manual = scenario.manual_muscle_sets
    targets = dict(manual)
    remaining = scenario.weekly_set_budget - sum(manual.values())
    automatic = {key: row.get("target_sets", 0) for key, row in profile_targets.items()
                 if key not in manual and row.get("target_sets", 0) > 0}
    allocation = split_cycle_targets(automatic, remaining)
    targets.update(allocation)
    issues = []
    if sum(targets.values()) < scenario.weekly_set_budget:
        issues.append(ScenarioIssue(code="unallocated_budget", requested=scenario.weekly_set_budget,
                                    planned=sum(targets.values())))
    focus = set(scenario.focus_muscles)
    for muscle in scenario.focus_muscles:
        if muscle not in available or targets.get(muscle, 0) <= 0:
            issues.append(ScenarioIssue(code="unavailable_accent", muscle=muscle))
            continue
        if muscle in manual:
            continue
        increase = round(targets[muscle] * 1.5) - targets[muscle]
        unmet = increase
        donors = sorted(key for key in targets if key not in focus and key not in manual)
        for donor in donors:
            share = min(unmet, max(0, targets[donor] - profile_targets[donor].get("min_floor", 0)))
            targets[donor] -= share
            targets[muscle] += share
            unmet -= share
            if not unmet:
                break
        if unmet:
            issues.append(ScenarioIssue(code="partial_accent", muscle=muscle,
                                        requested=increase, planned=increase - unmet))
    for muscle, count in sorted(targets.items()):
        if count and muscle not in available:
            issues.append(ScenarioIssue(code="unavailable_muscle", muscle=muscle, requested=count, planned=0))
    return targets, issues


def slot_targets(
    slots: list[tuple[str, ...]], targets: dict[str, int], cycle_days: int, cap: int,
) -> list[dict[str, int]]:
    result: list[dict[str, int]] = [{} for _ in slots]
    for muscle, weekly in sorted(targets.items()):
        indices = [index for index, muscles in enumerate(slots) if muscle in muscles]
        if not indices:
            continue
        sets = min(round(weekly * cycle_days / 7), len(indices) * cap)
        quotient, extra = divmod(sets, len(indices))
        for rank, index in enumerate(indices):
            result[index][muscle] = quotient + (rank < extra)
    return result


def walk_slots(
    start: date, until: date, slots: list[tuple[str, ...]], offset: int, blackout: set[int],
) -> Iterator[tuple[date, int, str]]:
    for elapsed in range((until - start).days + 1):
        day = start + timedelta(days=elapsed)
        index = offset % len(slots)
        resting = not slots[index]
        banned = day.weekday() in blackout
        yield day, index, "blackout" if banned else "rest" if resting else "training"
        if resting or not banned:
            offset += 1


def build_scenario_calendar(facts: ScenarioFacts, scenario: ScenarioInput, until: date) -> ScenarioCalendar:
    context = facts.context
    blueprint = context.splits[scenario.split_id]
    slots = sorted(blueprint.slots, key=lambda slot: slot.day_order)
    muscles = [day_muscles(slot.day) for slot in slots]
    inputs, issues = distribute_budget(scenario, context.volume_budget["weekly_targets"],
                                      {muscle for day in muscles for muscle in day})
    constraints = context.volume_budget.get("constraints", {})
    cap = constraints.get("max_sets_per_session_per_muscle", 10)
    targets = slot_targets(muscles, inputs, blueprint.length_days, cap)
    for muscle, weekly in sorted(inputs.items()):
        occurrences = sum(muscle in groups for groups in muscles)
        requested = round(weekly * blueprint.length_days / 7)
        if occurrences and requested > occurrences * cap:
            issues.append(ScenarioIssue(code="muscle_cap", muscle=muscle,
                                        requested=requested, planned=occurrences * cap))
    current = bool(context.active_split and scenario.split_id == context.active_split.blueprint_id)
    fallback_mapping = build_days_mapping(facts.micro_profile, [
        SlotView("active_rest" if not groups else str(getattr(slot.day.template_type, "value", slot.day.template_type)))
        for slot, groups in zip(slots, muscles, strict=True)
    ])
    mapping = facts.micro_mapping if current and len(facts.micro_mapping) == len(slots) else fallback_mapping
    target_id = context.goal.exercise_id
    protected_muscles = set(scenario.focus_muscles) | set(scenario.manual_muscle_sets)
    by_id = {exercise.id: exercise for exercise in facts.pool}
    target = by_id.get(target_id)
    target_muscle = to_system_key(target.main_muscle_group) if target else None
    can_forecast = (
        facts.goal_progression is not None and not context.goal.is_completed
        and target is not None and target_id not in facts.dislikes
        and (target.tracking_profile or {}).get("metric", "reps") == "reps"
        and any(day.get(target_muscle, 0) > 0 for day in targets)
    )

    @lru_cache(maxsize=None)
    def generate(index: int, micro: str, effort: str):
        slot = slots[index].day
        config = SelectionConfig(
            allowed_tracking_metrics=facts.generation.allowed_tracking_metrics,
            use_supersets=facts.generation.use_supersets,
            max_superset_size=facts.generation.max_superset_size,
            duration_minutes=scenario.duration_minutes, seed=index,
            favorite_exercise_ids=facts.favorites, disliked_exercise_ids=facts.dislikes,
            priority_exercise_id=target_id,
        )
        draft = build_day(
            slot.name, slot.name, targets[index], facts.pool, facts.allowed_equipment,
            facts.prehab, facts.level, config, day_effort=micro,
            timer_mode=facts.generation.timer_mode, fixed_rest_seconds=facts.generation.fixed_rest_seconds,
            rest_timer_policy=facts.generation.rest_timer_policy,
            resolved_targets=True, protected_muscles=protected_muscles,
        )
        exercises = []
        for row in draft.exercises:
            source = by_id[row.exercise_id]
            weightings = contribution(row.primary_muscle, source.secondary_muscle_groups, 1)
            metric = (source.tracking_profile or {}).get("metric", "reps")
            rep_min, rep_max = resolve_rep_range(row.fatigue_tier, DayTacticalType(micro)) if metric == "reps" else (None, None)
            rir = scenario.target_rir if scenario.target_rir is not None else resolve_rir(
                row.fatigue_tier, StrategicEffortTier(effort),
            )
            exercises.append(ScenarioExercise(
                exercise_id=row.exercise_id, name=row.name, sets=row.sets, muscle=to_system_key(row.primary_muscle),
                secondary_muscles=[key for key, value in weightings.items() if value.indirect],
                fatigue_tier=row.fatigue_tier, rep_min=rep_min, rep_max=rep_max, rir=rir,
            ))
        return draft, exercises

    start = context.read.start_date
    recovery_end = start + timedelta(days=13)
    rows = []
    goal_sessions = 0
    seen: dict[tuple[int, int], int] = {}
    for day, index, kind in walk_slots(start, max(until, recovery_end), muscles,
                                       facts.active_offset if current else 0, facts.blackout):
        in_block = facts.block is not None and day <= facts.block_end
        if day > recovery_end:
            if not can_forecast or goal_sessions >= params.MAX_SIMULATED_SESSIONS:
                break
            if not in_block:
                state = (day.weekday(), index)
                if seen.get(state) == goal_sessions:
                    break
                seen[state] = goal_sessions
        slot = slots[index].day
        if kind != "training":
            if day <= recovery_end:
                rows.append(ScenarioDay(date=day, kind=kind))
            continue
        micro = mapping.get(str(index + 1), {}).get("type")
        micro = micro if micro in {"easy", "medium", "hard"} else "medium"
        effort = position(facts.block, day).effort_tier if in_block else "medium"
        draft, exercises = generate(index, micro, effort)
        if not exercises:
            kind = "unfilled"
        if day <= recovery_end:
            if not draft.duration_limit_met:
                issues.append(ScenarioIssue(code="duration_exceeded", date=day,
                                            requested=scenario.duration_minutes * 60,
                                            planned=draft.estimated_duration_seconds))
            for muscle, requested in sorted(targets[index].items()):
                planned = sum(row.sets for row in exercises if row.muscle == muscle)
                if planned != requested:
                    issues.append(ScenarioIssue(
                        code="volume_shortfall" if planned < requested else "volume_rounded",
                        date=day, muscle=muscle, requested=requested, planned=planned,
                    ))
        has_lift = any(row.exercise_id == target_id and row.rep_max for row in exercises)
        if day <= recovery_end or has_lift:
            rows.append(ScenarioDay(date=day, kind=kind, name=slot.name, effort=effort,
                                    scheduled_time=facts.workout_times.get(day) if current else None,
                                    duration_seconds=draft.estimated_duration_seconds, exercises=exercises))
        goal_sessions += has_lift
    return ScenarioCalendar(rows, inputs, issues)
