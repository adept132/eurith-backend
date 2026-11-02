"""Current context for ordinary free additions; no exercise-only metric cache."""


async def initialize_free_tracking(db, row, workout, owner_id):
    from api.services.exercise_tracking.config import enabled
    if not enabled('P111_TRACKING_ENABLED'):
        return None
    from api.schemas.exercise_tracking import TrackingProfile
    from api.services.progression.dispatch import uses_metric_progression
    raw = row.exercise.tracking_profile
    if not raw or not uses_metric_progression(TrackingProfile.model_validate(raw)):
        return None
    from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility
    _, settings, gym, setups, bands = await replacement_environment(db, owner_id, workout)
    eligible, setup = replacement_eligibility(row.exercise, settings, gym, setups, bands)
    if not row.tracking_defaults:
        from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
        row.tracking_defaults = await assemble_current_tracking_defaults(db, row.exercise, gym, bands, setup=setup)
    return eligible


async def enrich_free_prescription(db, row, workout, owner_id):
    """Fill empty assignments from server history before any sets are recorded.

    Seen targets remain write-once. An offline no_basis is absence of an
    assignment, and can be filled when full history becomes available.
    """
    from api.services.exercise_tracking.config import enabled
    if not enabled('P111_ACCEPT_TRACKING_V1'):
        return
    available = await initialize_free_tracking(db, row, workout, owner_id)
    if available is None:
        return
    from api.services.progression.metric_repository import build_metric_context
    from api.services.progression.metric_engine import plan_metric_positions
    old = row.prescription
    if old and old.get('scheme') != 'metric_position':
        return
    assigned = {item['working_ordinal'] for item in (old or {}).get('sets', []) if item.get('target')}
    if all(ordinal in assigned for ordinal in range(1, (row.target_sets or 3) + 1)):
        return
    context = await build_metric_context(db, row, owner_id)
    if not available:
        context = context.model_copy(update={'history': ()})
    fresh = plan_metric_positions(context).model_dump(mode='json')
    existing = {item['working_ordinal']: item for item in (old or {}).get('sets', [])}
    fresh['sets'] = [existing.get(item['working_ordinal']) if existing.get(item['working_ordinal'], {}).get('target') else item for item in fresh['sets']]
    fresh['reason_code'] = fresh['sets'][0]['reason_code'] if fresh['sets'] else 'no_basis'
    row.prescription = fresh
    row.recommended_rir = fresh['target_rir']
    row.recommended_weight = row.recommended_rep_min = row.recommended_rep_max = None
    row.target_sets = len(fresh['sets'])
