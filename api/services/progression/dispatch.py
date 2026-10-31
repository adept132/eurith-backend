"""Explicit selection: legacy overrides never select a metric algorithm."""
from api.services.progression.metric_types import MetricContext, MetricPrescription
from api.services.progression.types import Prescription, SchemeContext


def uses_metric_progression(profile) -> bool:
    return profile.metric != 'reps' or profile.load_family != 'external'


def plan_tracking_exercise(legacy_ctx: SchemeContext, metric_ctx: MetricContext | None,
                          override: str | None = None) -> Prescription | MetricPrescription:
    if metric_ctx is not None and uses_metric_progression(metric_ctx.profile):
        from api.services.progression.metric_engine import plan_metric_positions
        return plan_metric_positions(metric_ctx)
    from api.services.progression.engine import plan_exercise
    from dataclasses import replace
    return plan_exercise(replace(legacy_ctx, metric_context=None), override)
