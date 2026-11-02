"""Online immutable replacement of exactly one owned plan slot.

The plan is authoritative for volume/range/RIR. No session structure, weights,
readiness or retained target identities enter this operation.
"""
import hashlib
import json
from datetime import date
from fastapi import HTTPException
from sqlalchemy import select, text
from api.services.models import WorkoutPlan, PlanReplacementOperation
from api.services.plan_replacement import (
    _load_target_plan, _load_affected_days, _idempotent_result, _clone_structure,
    _redirect_replacement, _parse_rep_range,
    PlanReplacementIdempotencyConflict,
)
from api.services.workout_structure import WorkoutStructureDraft, WorkoutStructureExerciseDraft
from api.schemas.plan_replacement import PlanReplacementResult
from api.services.replacements.context import _owned_exercise
from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility
from api.services.progression.resolve import KNOWN_SCHEMES, override_for


async def replace_plan_slot(db, owner_id, plan_id, source_plan_exercise_id,
                            candidate_id, full_slot, expected_revision, operation_id):
    if hasattr(full_slot, 'model_dump'):
        full_slot = full_slot.model_dump(mode='json')
    fingerprint = hashlib.sha256(json.dumps(dict(domain='p1-16-plan-slot-v1',
        plan_id=plan_id, source_plan_exercise_id=source_plan_exercise_id, candidate_id=candidate_id,
        full_slot=full_slot, expected_revision=expected_revision), sort_keys=True,
        separators=(',', ':')).encode()).hexdigest()
    await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(CAST(:key AS text), CAST(:owner AS bigint)))'),
                     dict(key=operation_id, owner=owner_id))
    try:
        replay = await _idempotent_result(db, owner_id, operation_id, fingerprint)
    except PlanReplacementIdempotencyConflict:
        raise HTTPException(409, dict(code='plan_operation_conflict'))
    if replay is not None:
        return replay
    # Include archived plans to distinguish stale owned revisions from missing access.
    owned = await db.scalar(select(WorkoutPlan).where(WorkoutPlan.id==plan_id,
        WorkoutPlan.app_user_id==owner_id).with_for_update())
    if owned is None:
        raise HTTPException(404, 'Plan not found')
    successor = await db.scalar(select(WorkoutPlan).where(WorkoutPlan.supersedes_plan_id==plan_id,
        WorkoutPlan.app_user_id==owner_id).order_by(WorkoutPlan.revision.desc()).limit(1))
    if owned.is_archived or owned.revision != expected_revision or successor is not None:
        raise HTTPException(409, dict(code='stale_plan_revision', revision=owned.revision,
            replacement_plan_id=successor.id if successor else None, refresh_preview=True))
    plan = await _load_target_plan(db, owner_id, plan_id)
    slot = next((row for row in plan.exercises if row.id==source_plan_exercise_id), None)
    if slot is None:
        raise HTTPException(404, 'Plan slot not found')
    if full_slot['target_sets'] != slot.target_sets:
        raise HTTPException(409, dict(code='plan_slot_changed', refresh_preview=True))
    if any(row.id != slot.id and row.exercise_id == candidate_id for row in plan.exercises):
        raise HTTPException(409, dict(code='plan_duplicate_candidate'))
    candidate = await _owned_exercise(db, owner_id, candidate_id)
    source = await _owned_exercise(db, owner_id, slot.exercise_id)
    if candidate_id == source.id:
        raise HTTPException(422, 'Candidate must differ from source')
    _, settings, gym, setups, bands = await replacement_environment(db, owner_id, plan)
    eligible, setup = replacement_eligibility(candidate, settings, gym, setups, bands)
    if not eligible:
        raise HTTPException(409, 'Replacement is unavailable')
    metric = (candidate.tracking_profile or {}).get('metric', 'reps')
    compatible = metric == (source.tracking_profile or {}).get('metric', 'reps')
    from api.schemas.exercise_tracking import TrackingProfile
    from api.services.progression.dispatch import uses_metric_progression
    metric_dispatch = bool(candidate.tracking_profile and uses_metric_progression(TrackingProfile.model_validate(candidate.tracking_profile)))
    inherited = slot.progression_scheme or full_slot.get('inherited_scheme')
    scheme = (override_for(settings, candidate_id) or (inherited if compatible and inherited in KNOWN_SCHEMES else None)) if not metric_dispatch else None
    drafts, metadata = [], []
    for row in plan.exercises:
        changed = row.id == slot.id
        low, high = _parse_rep_range(row.override_reps if not changed or compatible else None)
        tracking = row.tracking_prescription
        if changed:
            # A template stores only compatible metric range, never equipment,
            # source weights, assignment identities or retained target seeds.
            saved_range = tracking.get('range') if compatible and tracking else None
            if compatible and saved_range and metric == 'reps':
                low, high = int(saved_range['minimum']), (int(saved_range['maximum']) if saved_range.get('maximum') is not None else None)
            if metric_dispatch:
                if saved_range is None and compatible and low is not None:
                    saved_range = dict(minimum=low, maximum=high, increment=1)
                tracking = {'range': saved_range} if saved_range else None
            else:
                tracking = None
        drafts.append(WorkoutStructureExerciseDraft(exercise_id=candidate_id if changed else row.exercise_id,
            order_index=row.order_index, superset_group=str(row.superset_group_id) if row.superset_group_id else None,
            target_sets=row.target_sets, set_kinds=['normal']*row.target_sets,
            rep_min=low, rep_max=high, target_rir=row.override_rir if not changed or compatible else None,
            tracking_prescription=tracking))
        metadata.append(dict(**({"override_reps":row.override_reps} if not changed else {}), progression_scheme=scheme if changed else row.progression_scheme,
            load_mode=(setup.load_mode if setup else None) if changed else row.load_mode,
            setup_id=(setup.id if setup else None) if changed else row.setup_id,
            load_snapshot=None if changed else row.load_snapshot))
    structure = WorkoutStructureDraft(name=plan.name, exercises=drafts)
    days = await _load_affected_days(db, owner_id, plan_id, date.today(), for_update=True, exclude_all_sessions=True)
    clone = await _clone_structure(db, owner_id, plan, structure, slot_metadata=metadata, preserve_metadata=True)
    plan.future_replacement_plan_id = clone.id
    await _redirect_replacement(db, owner_id, plan, clone, days, date.today())
    db.add(PlanReplacementOperation(app_user_id=owner_id, idempotency_key=operation_id,
        request_fingerprint=fingerprint, new_plan_id=clone.id, affected_dates=[day.target_date.isoformat() for day in days]))
    await db.commit()
    return PlanReplacementResult(new_plan_id=clone.id, affected_dates=[day.target_date for day in days])
