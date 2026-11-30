from datetime import date, timedelta
from types import SimpleNamespace
from uuid import UUID

from api.schemas.goal_scenarios import ScenarioInput
from api.services.goal.scenario_calendar import distribute_budget, slot_targets, walk_slots
from api.services.goal import scenario_calendar


def input_for(**overrides):
    return ScenarioInput(**{
        "split_id": UUID(int=1), "weekly_set_budget": 26,
        "manual_muscle_sets": {"chest": 12}, "focus_muscles": ["chest", "quads"],
        **overrides,
    })


def test_manual_target_and_accent_use_one_budget():
    budget = {
        "chest": {"target_sets": 12, "min_floor": 4},
        "quads": {"target_sets": 8, "min_floor": 4},
        "lats": {"target_sets": 6, "min_floor": 4},
    }
    targets, issues = distribute_budget(input_for(), budget, {"chest", "quads", "lats"})
    assert targets == {"chest": 12, "quads": 10, "lats": 4}
    assert any(issue.code == "partial_accent" for issue in issues)
    cleared, _ = distribute_budget(input_for(focus_muscles=[]), budget, set(budget))
    assert cleared == {"chest": 12, "quads": 8, "lats": 6}


def test_unsupported_explicit_muscle_preserves_the_requested_budget():
    targets, issues = distribute_budget(input_for(focus_muscles=[]),
        {"quads": {"target_sets": 14, "min_floor": 4}}, {"quads"})
    assert targets == {"chest": 12, "quads": 14}
    assert any(issue.code == "unavailable_muscle" and issue.muscle == "chest" for issue in issues)


def test_alternative_split_drives_slots_and_budget_once():
    slots = [("chest",) if index % 2 == 0 else () for index in range(8)]
    targets = slot_targets(slots, {"chest": 12}, 8, 10)
    assert sum(day.get("chest", 0) for day in targets) == round(12 * 8 / 7)
    assert len([day for day in targets if day]) == 4
    start = date(2026, 12, 1)
    result = list(walk_slots(start, start + timedelta(days=7), slots, 0, set()))
    assert [index for _, index, state in result if state == "training"] == [0, 2, 4, 6]


def test_blackout_preserves_the_next_training_slot():
    start = date(2026, 12, 1)
    rows = list(walk_slots(start, start + timedelta(days=2), [("chest",), ()], 0,
                           {start.weekday()}))
    assert [(index, state) for _, index, state in rows] == [
        (0, "blackout"), (0, "training"), (1, "rest"),
    ]


def test_far_deadline_with_blackouts_stops_at_the_repeating_schedule(monkeypatch):
    start = date(2026, 12, 1)
    split_id = UUID(int=1)
    muscle = SimpleNamespace(muscle_group_id="chest")
    split = SimpleNamespace(length_days=1, slots=[SimpleNamespace(
        day_order=1, day=SimpleNamespace(template_type="push", muscle_targets=[muscle]),
    )])
    context = SimpleNamespace(read=SimpleNamespace(start_date=start), splits={split_id: split},
        active_split=None, goal=SimpleNamespace(exercise_id=1, is_completed=False),
        volume_budget={"weekly_targets": {"chest": {"target_sets": 12}}})
    facts = SimpleNamespace(context=context, pool=[SimpleNamespace(id=1, main_muscle_group="chest", tracking_profile=None)],
        goal_progression=object(), micro_profile="even", micro_mapping={}, dislikes=set(),
        active_offset=0, blackout=set(range(7)), block=None)

    def guarded_walk(*args):
        for index, row in enumerate(walk_slots(*args)):
            assert index < 23
            yield row

    monkeypatch.setattr(scenario_calendar, "walk_slots", guarded_walk)
    result = scenario_calendar.build_scenario_calendar(facts, input_for(), date.max)
    assert len(result.days) == 14
    assert all(row.kind == "blackout" for row in result.days)
