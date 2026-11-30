from datetime import date
from types import SimpleNamespace

from api.services.goal.scenario_comparison import comparable_eta_delta, future_sessions, summarize_scenario
from api.services.goal.simulate import _with_scenario_targets
from api.services.goal.types import FutureSession
from api.services.progression.types import Prescription, SetPrescription


def test_eta_reads_final_target_sessions_and_rir():
    daily = SimpleNamespace(date=date(2026, 12, 1), kind="training", effort="medium",
        exercises=[SimpleNamespace(exercise_id=1, sets=10, rir=0, rep_min=8, rep_max=10)])
    session, = future_sessions([daily], 1)
    assert session.prescription_sets == 10
    assert session.target_rir == 0
    assert session.rep_range == (8, 10)


def test_time_trimmed_scenario_excludes_the_percent_scheme_top_set():
    original = Prescription("percent_1rm", (
        SetPrescription(1, 70, 3, 3, 2), SetPrescription(2, 80, 3, 3, 2),
        SetPrescription(3, 150, 3, None, 1, "amrap"),
    ), "", "")
    future = FutureSession(date(2026, 12, 1), "medium", 2, target_rir=0, rep_range=(8, 10))
    limited = _with_scenario_targets(original, future)
    assert [(row.weight_kg, row.rep_min, row.rep_max, row.rir) for row in limited.sets] == [
        (70, 8, 10, 0), (80, 8, 10, 0),
    ]
    assert _with_scenario_targets(original, FutureSession(future.date, "medium", 2)) == original


def test_eta_comparison_uses_one_basis_and_handles_missing_history():
    a = SimpleNamespace(nominal=date(2027, 2, 12), calibrated=date(2027, 2, 15))
    b = SimpleNamespace(nominal=date(2027, 2, 19), calibrated=None)
    assert comparable_eta_delta(a, b) == (7, "nominal")
    assert comparable_eta_delta(b, a) == (-7, "nominal")
    assert comparable_eta_delta(a, SimpleNamespace(nominal=None, calibrated=None)) == (None, None)


def test_summary_counts_unique_working_sets_and_first_seven_days():
    start = date(2026, 12, 1)
    rows = [SimpleNamespace(date=date(2026, 12, d), kind="training", duration_seconds=3600,
                            exercises=[SimpleNamespace(exercise_id=1, sets=4, muscle="chest")])
            for d in (1, 3, 5, 8)]
    result = summarize_scenario(rows, start, 1)
    assert (result.minutes, result.working_sets, result.target_sessions) == (180, 12, 3)
