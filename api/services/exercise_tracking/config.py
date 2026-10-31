"""Creation and offline fact acceptance are deliberately separate rollout gates."""
import os
from api.schemas.exercise_tracking import P111_RULES_VERSION


def enabled(name):
    return os.getenv(name, '').lower() in {'true', '1', 'yes'}


def capabilities():
    return {'schema_versions': [1], 'write_enabled': enabled('P111_TRACKING_ENABLED'),
            'rules_version': P111_RULES_VERSION, 'fatigue_mode': 'legacy'}
