"""Read-only adapters over the existing progression dispatchers.

Only the candidate's own history enters this module. Transient rows are never
added to the session, and progression state/settings are never written.
"""
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid5, NAMESPACE_URL
from fastapi import HTTPException
from sqlalchemy import select
from api.schemas.exercise_tracking import TrackingRange
from api.schemas.replacements import ReplacementAssignment, ReplacementContext, ReplacementSlot
from api.services.progression.engine import plan_exercise
from api.services.progression.resolve import KNOWN_SCHEMES, override_for
from api.services.replacements.policy import context_fingerprint


def classic_fact_compatible(fact, probe, *, machine_context=False):
    from api.services.exercise_tracking.legacy import legacy_scalar_eligible
    from api.services.exercise_tracking.compatibility import recommendation_compatible
    from api.schemas.exercise_tracking import TrackingSetSnapshot
    raw=fact.performance_snapshot
    if not legacy_scalar_eligible(raw): return False
    if fact.load_mode in ('stack','plate_loaded') and not machine_context: return False
    if raw is None: return True
    if probe is None: return False  # changed/unknown profile cannot reuse canonical targets
    try: return recommendation_compatible(TrackingSetSnapshot.model_validate(raw),probe,{})
    except ValueError: return False


def accepted_structure(raw, slot, metric):
    """Only absent/nonapplicable structure can be accepted; quota is authoritative."""
    from api.schemas.exercises import AcceptedReplacementStructure
    from api.schemas.exercise_tracking import TrackingValidationError
    from pydantic import ValidationError
    try:
        value = AcceptedReplacementStructure.model_validate(raw).model_dump(mode='json')
    except (ValidationError, TrackingValidationError, ValueError) as exc:
        raise HTTPException(422, dict(code='replacement_structure_invalid')) from exc
    if value['metric'] != metric or (slot['metric'] == metric and slot.get('range') is not None and slot.get('target_rir') is not None):
        raise HTTPException(422, dict(code='replacement_structure_not_applicable'))
    if slot['metric'] == metric:
        original_range=slot.get('range')
        if original_range is not None:
            normalized=TrackingRange.model_validate(original_range if 'minimum' in original_range else dict(minimum=original_range['rep_min'],maximum=original_range['rep_max'],increment=1)).model_dump(mode='json')
            if normalized != value['range']:
                raise HTTPException(422,dict(code='replacement_structure_not_applicable'))
        if slot.get('target_rir') is not None and slot['target_rir'] != value['target_rir']:
            raise HTTPException(422,dict(code='replacement_structure_not_applicable'))
    return value


def assignment_from_context(ctx, candidate_id, slot, context, explicit_scheme=None) -> ReplacementAssignment:
    count=slot['remaining_sets']
    metric=ctx.metric_context.profile.metric if ctx.metric_context else 'reps'
    compatible=slot['metric']==metric
    raw=context.get('assignment_environment',{}).get('replacement_structure')
    structure=accepted_structure(raw,slot,metric) if raw is not None else None
    fingerprint=context_fingerprint(context)
    range_value=structure['range'] if structure else slot['range'] if compatible else None
    rir=structure['target_rir'] if structure else slot['target_rir'] if compatible and slot['target_rir'] is not None else ctx.target_rir
    inherited=slot['inherited_scheme'] if compatible else None
    override=explicit_scheme if explicit_scheme in KNOWN_SCHEMES else inherited if inherited in KNOWN_SCHEMES else None
    result=dict(exercise_id=candidate_id,target_sets=count if count is not None else 0,metric=metric,
        range=range_value,target_rir=rir,scheme=override,prescription=None,basis='manual_required',
        completeness=list(context['completeness']),context_fingerprint=fingerprint)
    if count is None:
        raise HTTPException(422,dict(code='slot_incomplete',field='remaining_sets'))
    if count==0: return result
    if ctx.metric_context is None and range_value and (range_value.get('rep_max') if 'rep_min' in range_value else range_value.get('maximum')) is None:
        result['completeness']=sorted(set(result['completeness']+['open_range_manual_required']))
        return result
    ctx=replace(ctx,target_sets=count,target_rir=rir,volume_already_adapted=bool(slot.get('volume_adapted')))
    if ctx.metric_context:
        mc=ctx.metric_context
        r=TrackingRange.model_validate(range_value if range_value and 'minimum' in range_value else
            dict(minimum=range_value['rep_min'],maximum=range_value['rep_max'],increment=1) if range_value else mc.range.model_dump())
        changed=r!=mc.range or rir!=mc.target_rir
        mc=mc.model_copy(update=dict(range=r,target_rir=rir,working_ordinals=tuple(range(1,count+1)),retained_targets={}))
        # First resolve physical compatibility using the existing engine; only
        # then seed changed assignments from those own targets with a new identity.
        basis_history=tuple(f.model_copy(update={'snapshot':f.snapshot.model_copy(update={
            'result':f.snapshot.result.model_copy(update={'state':'pending'})})}) for f in mc.history)
        initial=plan_exercise(replace(ctx,metric_context=mc.model_copy(update={'history':basis_history})))
        retained={}
        for s in initial.sets:
            if s.target and (changed or s.target.target_rir!=rir or s.target.value<r.minimum or (r.maximum is not None and s.target.value>r.maximum)):
                value=max(r.minimum,min(s.target.value,r.maximum) if r.maximum is not None else s.target.value)
                retained[s.working_ordinal]=s.target.model_copy(update=dict(value=value,target_rir=rir,
                    assignment_id=uuid5(NAMESPACE_URL,f'{fingerprint}:{candidate_id}:{s.working_ordinal}')))
        ctx=replace(ctx,metric_context=mc.model_copy(update={'retained_targets':retained}))
        prescription=plan_exercise(ctx)
        result.update(range=prescription.range.model_dump(mode='json'),scheme='metric_position',prescription=prescription.model_dump(mode='json'))
        if all(s.target is not None for s in prescription.sets): result['basis']='own_history'
    else:
        low=range_value.get('rep_min',range_value.get('minimum')) if range_value else ctx.rep_min
        high=range_value.get('rep_max',range_value.get('maximum')) if range_value else ctx.rep_max
        if high is None: high=low
        ctx=replace(ctx,rep_min=int(low),rep_max=int(high))
        def compatible_target(target):
            return target is None or (low<=target.rep_min<=high and target.rep_max is not None
                and target.rep_min<=target.rep_max<=high and target.rir==rir)
        def compatible_prescription(p):
            if p is None: return True
            old_range=p.basis.get('rep_range')
            return (old_range==[low,high] if old_range else all(s.rep_min==low and s.rep_max==high for s in p.sets)) and all(compatible_target(s) for s in p.sets) and (override is None or p.scheme==override)
        # Retain measured strength but remove comparisons against a different
        # assignment before engine rebuild_state() can reconstruct miss counters.
        # Shown targets override the session prescription in evaluate(), including
        # sessions without a prescription. Check each target, but keep its known
        # parent scheme/range: numeric containment alone cannot prove compatibility.
        def comparison_session(session):
            parent=session.prescription if session.prescription is not None else session.initial_prescription
            parent_compatible=compatible_prescription(parent)
            return replace(session,
                prescription=session.prescription if compatible_prescription(session.prescription) else None,
                initial_prescription=session.initial_prescription if compatible_prescription(session.initial_prescription) else None,
                sets=tuple(f if parent_compatible and compatible_target(f.shown_target)
                    else replace(f,shown_target=None) for f in session.sets))
        history=replace(ctx.history,sessions=tuple(comparison_session(s) for s in ctx.history.sessions))
        ctx=replace(ctx,history=history)
        prescription=plan_exercise(ctx,override=override)
        result.update(scheme=prescription.scheme,range=range_value or dict(rep_min=low,rep_max=high))
        if prescription.sets:
            result.update(prescription=replace(prescription,basis={**prescription.basis,'exercise_id':candidate_id}).to_dict(),basis='own_history',target_sets=len(prescription.sets))
    return result


async def build_replacement_assignment(db, owner_id, candidate_id: int, slot: ReplacementSlot, context: ReplacementContext) -> ReplacementAssignment:
    from api.services.replacements.context import _owned_exercise
    from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility
    from api.services.exercise_tracking.current_equipment import assemble_current_tracking_defaults
    from api.services.progression import repository as repo
    from api.services.models import WorkoutSession, WorkoutSessionExercise
    exercise=await _owned_exercise(db,owner_id,candidate_id)
    workout=None
    if context['context_kind']=='active_session' and context.get('source_session_exercise_uuid'):
        workout=(await db.scalars(select(WorkoutSession).join(WorkoutSessionExercise).where(
            WorkoutSession.app_user_id==owner_id,WorkoutSessionExercise.client_uuid==context['source_session_exercise_uuid']))).first()
    if workout is None and context['context_kind']=='active_session' and context.get('assignment_environment'):
        workout=SimpleNamespace(**context['assignment_environment'])
    profile,settings,gym,setups,bands=await replacement_environment(db,owner_id,workout,draft_gym_profile_id=context.get('assignment_environment',{}).get('gym_profile_id') if context['context_kind']!='active_session' else None)
    eligible,setup=replacement_eligibility(exercise,settings,gym,setups,bands)
    if not eligible: raise HTTPException(409,'Replacement is unavailable')
    same_metric=slot['metric']==(exercise.tracking_profile or {}).get('metric','reps')
    row=SimpleNamespace(exercise=exercise,exercise_id=candidate_id,target_sets=slot['remaining_sets'],
        recommended_rep_min=None,recommended_rep_max=None,recommended_rir=slot['target_rir'] if same_metric else None,tracking_defaults=None,
        workout_session_id=getattr(workout,'id',None))
    if exercise.tracking_profile:
        row.tracking_defaults=await assemble_current_tracking_defaults(db,exercise,gym,bands,setup=setup)
    phase=await repo.resolve_phase_effort_tier(db,getattr(workout,'app_user_mesocycle_id',None),getattr(workout,'mesocycle_phase',None),training_block_id=getattr(workout,'training_block_id',None))
    from api.services.readiness.types import ReadinessVerdict
    readiness=ReadinessVerdict.from_dict(context['readiness']) if context.get('readiness') else None
    ctx=await repo.build_context(db,row,owner_id,getattr(profile,'experience_level',None),settings,phase_effort_tier=phase,readiness=readiness)
    # External history must match the candidate's current metric and physical
    # basis too; legacy scalar logs remain usable for portable external loads.
    if ctx.metric_context is None:
        from api.services.load_context import resolve_load_context
        load_context=resolve_load_context(exercise.equipment_needed or [],None,gym,[setup],setup.load_mode,settings) if setup is not None else None
        probe=None
        if row.tracking_defaults:
            from api.schemas.exercise_tracking import TrackingSetSnapshot
            probe=TrackingSetSnapshot.model_validate(dict(schema_version=1,profile=exercise.tracking_profile,
                equipment_context=row.tracking_defaults['equipment']['context'],result=dict(state='pending',load=dict(mode='external_weight',weight_kg=0))))
        if setup is not None and load_context is None:
            from api.services.progression.types import ExerciseHistory
            ctx=replace(ctx,history=ExerciseHistory(candidate_id))
        else:
            ctx=replace(ctx,history=await repo.load_history(db,owner_id,candidate_id,load_context=load_context,
                fact_filter=lambda fact:classic_fact_compatible(fact,probe,machine_context=load_context is not None)))
    return assignment_from_context(ctx,candidate_id,slot,context,override_for(settings,candidate_id))


async def preview_replacement(db,owner_id,request):
    from api.services.replacements.context import contextual_alternatives
    response=await contextual_alternatives(db,owner_id,request)
    candidate_id=request.get('candidate_exercise_id')
    if not candidate_id: raise HTTPException(422,'candidate_exercise_id required')
    candidate=next((c for c in response['candidates'] if c['exercise_id']==candidate_id),None)
    manual=request.get('selection_source')=='manual'
    if candidate is None and manual:
        from api.services.replacements.context import _owned_exercise,exercise_projection
        from api.services.replacements.policy import rank_candidate
        source=await _owned_exercise(db,owner_id,request['source_exercise_id'])
        exercise=await _owned_exercise(db,owner_id,candidate_id)
        candidate={**rank_candidate(exercise_projection(source),exercise_projection(exercise),response['context']),
            'exercise':exercise_projection(exercise)}
    if candidate is None: raise HTTPException(409,'Replacement is unavailable')
    context=response['context']
    if request.get('accepted_structure') is not None:
        metric=(candidate['exercise'].get('tracking_profile') or {}).get('metric','reps')
        structure=accepted_structure(request['accepted_structure'],context['slot'],metric)
        context={**context,'assignment_environment':{**context.get('assignment_environment',{}),'replacement_structure':structure}}
    fingerprint=context_fingerprint(context)
    candidate={**candidate,'context_fingerprint':fingerprint}
    if request.get('expected_context_fingerprint') not in (None,fingerprint): raise HTTPException(409,'Replacement context changed')
    assignment=await build_replacement_assignment(db,owner_id,candidate_id,context['slot'],context)
    return dict(context=context,candidate=candidate,assignment=assignment,context_fingerprint=fingerprint,selection_source='manual' if manual else 'recommended')
