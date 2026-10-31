"""Read old facts verbatim; never consult mutable exercise metadata."""
from dataclasses import dataclass
from typing import Any
from copy import deepcopy
from api.schemas.exercise_tracking import TrackingSetSnapshot

@dataclass(frozen=True)
class LegacySetFact:
    weight: Any
    reps: int | None
    set_type: str | None
    effort_level: str | None
    is_completed: bool | None
    load_mode: str | None
    gym_profile_id: Any
    setup_id: Any
    load_snapshot: Any
    shown_target_snapshot: Any
    analytics_load_snapshot: Any

def read_tracking_set(row) -> TrackingSetSnapshot | LegacySetFact:
    if row.performance_snapshot is not None:
        return TrackingSetSnapshot.model_validate(row.performance_snapshot)
    return LegacySetFact(**{name: deepcopy(getattr(row, name)) for name in LegacySetFact.__dataclass_fields__})
