from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from api.services.fatigue.recovery import RecoveryObservation
from api.services.goal.scenario_recovery import project_scenario_recovery


def test_fourteen_local_dates_cross_dst_and_share_a_baseline():
    zone = ZoneInfo("Europe/Berlin")
    start = date(2027, 3, 25)
    end = datetime.combine(start, time(8), zone)
    history = [RecoveryObservation(end - timedelta(days=i), 4 + i % 3, {"chest": 3},
                                   ("chest",), "legacy") for i in range(1, 25)]
    rows = project_scenario_recovery(history, [], start, zone, ["chest"])
    assert [row.date for row in rows] == [start + timedelta(days=i) for i in range(14)]
    assert all(row.sampled_at.hour == 8 for row in rows)
    assert rows[0].sampled_at.utcoffset() != rows[-1].sampled_at.utcoffset()
    assert all(row.systemic.band is not None for row in rows)


def test_before_known_session_and_after_unknown_time_use_correct_doses():
    zone = ZoneInfo("UTC")
    start = date(2026, 12, 1)
    work = SimpleNamespace(sets=4, rep_max=8, rir=2, muscle="chest", secondary_muscles=[],
                           fatigue_tier=2)
    known = SimpleNamespace(date=start, kind="training", scheduled_time=time(8),
                            exercises=[work], name="Push")
    unknown = SimpleNamespace(date=start + timedelta(days=1), kind="training",
                              scheduled_time=None, exercises=[work], name="Push")
    rows = project_scenario_recovery([], [known, unknown], start, zone, ["chest"])
    assert rows[0].pre_workout is not None
    assert rows[0].pre_workout.systemic == rows[0].systemic
    assert rows[1].workout_at.hour == 18
    assert rows[1].time_assumed and rows[1].pre_workout is None
    assert rows[1].muscles["chest"].reason == "insufficient_history"
