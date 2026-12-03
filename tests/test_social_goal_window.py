from datetime import datetime, timezone

from api.services.social.goals import goal_window


def test_window_uses_local_midnight_after_seven_local_dates():
    start = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)
    assert goal_window(start, "Europe/Moscow") == (
        start, datetime(2026, 12, 13, 21, tzinfo=timezone.utc),
    )


def test_window_uses_end_offset_after_daylight_saving_transition():
    start = datetime(2026, 10, 23, 12, tzinfo=timezone.utc)
    assert goal_window(start, "Europe/Paris")[1] == datetime(
        2026, 10, 29, 23, tzinfo=timezone.utc
    )
