"""Validate durable offline assignments without re-planning the shown target.

The workout lock held by sync serializes the ledger and row revision together.
Fingerprints detect inconsistent evidence; they are never authorization tokens.
"""
import json
from copy import deepcopy
from fastapi import HTTPException
from sqlalchemy import select, text
from api.services.models import AppUser, WorkoutPlan, WorkoutPlanExercise
from api.services.replacements.context import _owned_exercise, row_dict, slot_from_row
from api.services.replacements.policy import context_fingerprint, normalize_working_fact
from api.schemas.replacements import ApplySessionReplacementRequest, ReplacementResult


def conflict(message):
    raise HTTPException(409, message)


def factual(raw):
    result = (raw.get('performance_snapshot') or raw.get('tracking_snapshot') or {}).get('result') or {}
    return (normalize_working_fact({**raw, 'client_uuid':raw.get('client_uuid') or 'legacy'})['state'] in ('performed', 'skipped')
            or bool((raw.get('warmup_snapshot') or {}).get('manually_edited'))
            or any(raw.get(k) is not None for k in ('weight','reps','effort_level','notes'))
            or any(result.get(k) is not None for k in ('actual_reps','actual_seconds','actual_steps','effort_level','goal_met'))
            or result.get('load') is not None)


def fact_signature(raw):
    from api.schemas.sync import SyncSetSnapshot
    parsed=SyncSetSnapshot.model_validate({**raw,'client_uuid':raw.get('client_uuid') or 'legacy'}).model_dump()
    return {k:parsed.get(k) for k in ('weight','reps','is_completed','performance_snapshot','notes','effort_level','set_type','parent_client_uuid','warmup_snapshot','shown_target_snapshot')}


def persisted_facts(row):
    parents={s.id:s.client_uuid for s in row.sets}
    return [{**row_dict(s),'parent_client_uuid':parents.get(s.parent_set_id)} for s in row.sets]


async def validate_slot(db, owner_id, workout, slot_id):
    if slot_id is None:
        return
    slot = (await db.scalars(select(WorkoutPlanExercise).join(WorkoutPlan).where(
        WorkoutPlanExercise.id == slot_id, WorkoutPlan.app_user_id == owner_id,
        WorkoutPlan.id == workout.plan_id))).first()
    if slot is None:
        raise HTTPException(404, 'Plan slot not found')
    return slot


async def validate_replacement_journal(db, owner_id, workout, payload, loaded_rows):
    """Return validated final row operations, persisting minimal replay evidence."""
    if workout.plan_id is not None:
        owned_plan=await db.scalar(select(WorkoutPlan.id).where(
            WorkoutPlan.id==workout.plan_id,WorkoutPlan.app_user_id==owner_id))
        if owned_plan is None:
            raise HTTPException(404,'Plan not found')
    ledger = deepcopy(workout.replacement_operations or {})
    current = {r.client_uuid: dict(exercise_id=r.exercise_id, replacement_context=r.replacement_context,
               target_sets=r.target_sets, source_plan_exercise_id=r.source_plan_exercise_id,
               sets=persisted_facts(r), server_id=r.id) for r in loaded_rows if r.client_uuid}
    rows_by_id = {r.id:r for r in loaded_rows}
    final = {s.client_uuid:s for s in payload.exercises if not s.deleted}
    deletion_intents = {s.client_uuid:s for s in payload.exercises if s.deleted}
    if final.keys() & deletion_intents.keys():
        conflict('Contradictory row deletion intent')
    deletion_cache = {}

    async def deletion_confirmed(uuid):
        """Only an explicit matching intent or owned durable tombstone is proof."""
        if uuid in deletion_cache:
            return deletion_cache[uuid]
        intent=deletion_intents.get(uuid)
        if intent is not None:
            if intent.server_id is not None:
                row=rows_by_id.get(intent.server_id)
                from api.services.models import SyncTombstone
                prior_deletion = row is None and await db.scalar(select(SyncTombstone.id).where(
                    SyncTombstone.app_user_id==owner_id,SyncTombstone.workout_session_id==workout.id,
                    SyncTombstone.entity_type=='workout_exercise',SyncTombstone.client_uuid==uuid,
                    SyncTombstone.server_id==intent.server_id).limit(1))
                if (row is None and not prior_deletion) or (row is not None and row.client_uuid not in (None,uuid)) or any(
                    r.client_uuid==uuid and r.id!=intent.server_id for r in loaded_rows):
                    raise HTTPException(404,'Deleted replacement row not found')
            deletion_cache[uuid]=True
        else:
            from api.services.workout_tombstones import child_was_deleted
            deletion_cache[uuid]=await child_was_deleted(db,workout,'workout_exercise',uuid)
        return deletion_cache[uuid]
    validated = {}
    newly_applied = set()
    owner = await db.get(AppUser,owner_id) if payload.replacement_operations else None
    for record in payload.replacement_operations:
        try:
            op, assignment, ctx, source, result = (record[k] for k in ('operation','assignment','context','source','result'))
            key = op['operation_id']
            if not isinstance(key,str) or not key:
                conflict('Invalid operation identity')
            original = json.loads(record['request_payload'])
            aliases = record.get('catalog_id_map') or {}
            def project(eid):
                return aliases.get(str(eid), eid)
            for old, new in aliases.items():
                # Temporary catalog IDs can only map to this owner's custom rows.
                ex = await _owned_exercise(db, owner_id, new)
                if (int(old) >= 0 or ex.app_user_id != owner_id or ex.source != 'custom'
                    or not ex.client_uuid or (record.get('catalog_uuid_map') or {}).get(old) != ex.client_uuid
                    or len(set(aliases.values())) != len(aliases)):
                    conflict('Invalid catalog alias')
            original_op = deepcopy(original['operation'])
            original_op['target_exercise_id'] = project(original_op['target_exercise_id'])
            original_assignment = deepcopy(original['assignment'])
            original_assignment['exercise_id'] = project(original_assignment['exercise_id'])
            basis = (original_assignment.get('prescription') or {}).get('basis')
            if basis and 'exercise_id' in basis:
                basis['exercise_id'] = project(basis['exercise_id'])
            if (original_op != op or original_assignment != assignment or original['context'] != ctx
                    or original['local_revision'] != record['local_revision']
                    or original.get('selection_source') != record.get('selection_source')):
                conflict('Operation payload changed')
            if key in ledger:
                saved = ledger[key]
                if saved['request_payload'] != record['request_payload'] or saved['operation'] != op or saved['result'] != result:
                    conflict('Operation replay changed')
                for uuid in (op['source_session_exercise_uuid'],result['target_session_exercise_uuid']):
                    if uuid in deletion_intents:
                        await deletion_confirmed(uuid)
                validated[result['target_session_exercise_uuid']] = op
                continue
            if op.get('expected_workout_version') is not None and op['expected_workout_version'] != (workout.sync_version or 0):
                conflict('Workout version changed')
            fp = context_fingerprint(ctx)
            if (ctx['owner_scope'] not in (f'account:{owner_id}',f'local:{owner.firebase_uid}') or ctx['rules_version'] != 'p1-16-v1'
                or ctx['context_kind'] != 'active_session' or fp != op['context_fingerprint']
                or fp != assignment['context_fingerprint']):
                conflict('Invalid replacement context')
            source_uuid = op['source_session_exercise_uuid']
            if source_uuid != source['client_uuid'] or source_uuid != ctx['source_session_exercise_uuid']:
                conflict('Source identity changed')
            sid = source.get('server_id')
            if sid is not None and (sid not in rows_by_id or rows_by_id[sid].client_uuid not in (None,source_uuid)):
                raise HTTPException(404,'Source row not found')
            prior = current.get(source_uuid)
            if prior is None and sid is not None:
                r = rows_by_id[sid]
                prior = dict(exercise_id=r.exercise_id,replacement_context=r.replacement_context,target_sets=r.target_sets,
                             source_plan_exercise_id=r.source_plan_exercise_id,sets=persisted_facts(r))
            evidence = deepcopy(source)
            evidence['exercise_id'] = project(source['exercise_id'])
            if evidence['exercise_id'] != project(ctx['source_exercise_id']):
                conflict('Source exercise changed')
            prior_op = (prior or source).get('replacement_context') or {}
            if prior and (prior['exercise_id'] != evidence['exercise_id'] or prior_op.get('assignment_revision',0) != (source.get('replacement_context') or {}).get('assignment_revision',0)):
                conflict('Source assignment changed')
            if prior and prior_op.get('operation_id') != (source.get('replacement_context') or {}).get('operation_id'):
                conflict('Source operation changed')
            if type(op['assignment_revision']) is not int or op['assignment_revision'] != prior_op.get('assignment_revision',0)+1:
                conflict('Invalid assignment revision')
            if prior_op and prior_op.get('operation_id') not in ledger:
                conflict('Missing prior replacement proof')
            known_sets = {s.get('client_uuid'):s for s in (prior or {}).get('sets',[]) if factual(s)}
            source_sets = {s.get('client_uuid'):s for s in source.get('sets',[]) if not s.get('deleted')}
            for uuid, fact in known_sets.items():
                incoming = source_sets.get(uuid)
                if incoming is None or fact_signature(incoming) != fact_signature(fact):
                    conflict('Source facts changed')
            for fact in source.get('sets',[]):
                if fact.get('server_id') is not None and not any(s.id==fact['server_id'] and s.client_uuid in (None,fact['client_uuid']) for r in loaded_rows if r.id==sid for s in r.sets):
                    raise HTTPException(404,'Source set not found')
            source_ex = await _owned_exercise(db,owner_id,evidence['exercise_id'])
            slot = slot_from_row(evidence,source_ex)
            if (slot['remaining_sets'] is None or slot['remaining_sets'] <= 0
                or slot['remaining_sets'] != assignment['target_sets'] or slot['remaining_sets'] != ctx['slot']['remaining_sets']
                or prior and prior['target_sets'] is not None and prior['target_sets'] != source.get('target_sets')):
                conflict('Replacement quota changed')
            slot_id=op.get('source_plan_exercise_id')
            if slot_id != ctx['slot'].get('source_plan_exercise_id') or slot_id != source.get('source_plan_exercise_id'):
                conflict('Plan provenance changed')
            await validate_slot(db,owner_id,workout,slot_id)
            confirmed_slot=(prior or {}).get('source_plan_exercise_id')
            if confirmed_slot is not None:
                if slot_id != confirmed_slot:
                    conflict('Persisted source plan provenance changed')
            elif slot_id is not None:
                matches=list((await db.scalars(select(WorkoutPlanExercise).where(
                    WorkoutPlanExercise.plan_id==workout.plan_id,WorkoutPlanExercise.exercise_id==source_ex.id))).all())
                if len(matches)!=1 or matches[0].id!=slot_id:
                    conflict('Source plan slot cannot be confirmed unambiguously')
            candidate = await _owned_exercise(db,owner_id,op['target_exercise_id'])
            structure=ctx.get('assignment_environment',{}).get('replacement_structure')
            if structure is not None:
                from api.services.replacements.assignment import accepted_structure
                accepted=accepted_structure(structure,slot,(candidate.tracking_profile or {}).get('metric','reps'))
                if assignment['metric']!=accepted['metric'] or assignment['range']!=accepted['range'] or assignment['target_rir']!=accepted['target_rir']:
                    conflict('Replacement structure changed')
            if assignment['exercise_id'] != candidate.id or candidate.id == source_ex.id:
                conflict('Invalid candidate')
            from api.services.exercise_tracking.replacements import replacement_environment, replacement_eligibility
            _,settings,gym,setups,bands = await replacement_environment(db,owner_id,workout)
            if not replacement_eligibility(candidate,settings,gym,setups,bands)[0]:
                conflict('Replacement unavailable')
            if record.get('selection_source') != 'manual':
                from api.services.exercise_search_service import ExerciseSearchService
                prefs = await ExerciseSearchService.preference_map(db,owner_id)
                if prefs.get(candidate.id)=='disliked' or ctx.get('pain_by_exercise',{}).get(str(candidate.id))=='limit':
                    conflict('Replacement unavailable')
            target_uuid = result['target_session_exercise_uuid']
            has_facts = bool(source.get('skip_remaining')) or any(factual(s) for s in source.get('sets',[]) if not s.get('deleted'))
            if (has_facts and target_uuid==source_uuid or not has_facts and target_uuid!=source_uuid
                or result['status'] != ('added' if has_facts else 'replaced') or not result['session_applied']
                or result['remaining_sets'] != assignment['target_sets']):
                conflict('Invalid replacement result')
            if has_facts and not await deletion_confirmed(source_uuid):
                retained=final.get(source_uuid)
                if retained is None or retained.exercise_id!=source_ex.id:
                    conflict('Source facts must remain attached')
                retained_facts={s.client_uuid:s.model_dump(mode='json') for s in retained.sets if not s.deleted}
                for fact in source.get('sets',[]):
                    if not factual(fact) or fact.get('deleted'):
                        continue
                    incoming=retained_facts.get(fact['client_uuid'])
                    if incoming is None or fact_signature(incoming) != fact_signature(fact):
                        conflict('Source facts changed')
            if any(uuid != source_uuid and r['exercise_id']==candidate.id for uuid,r in current.items()):
                conflict('Duplicate replacement candidate')
            current[target_uuid] = dict(exercise_id=candidate.id,replacement_context=op,target_sets=assignment['target_sets'],source_plan_exercise_id=slot_id,sets=[])
            ledger[key] = dict(request_payload=record['request_payload'],operation=op,result=result,assignment=assignment)
            validated[target_uuid] = op
            newly_applied.add(target_uuid)
        except (KeyError,TypeError,ValueError) as error:
            raise HTTPException(409,'Invalid replacement evidence') from error
    for uuid in newly_applied:
        if await deletion_confirmed(uuid):
            continue
        if uuid not in final or final[uuid].replacement_context != current[uuid]['replacement_context']:
            conflict('Final snapshot does not contain the applied assignment')
    for uuid, snap in final.items():
        plan_slot=await validate_slot(db,owner_id,workout,snap.source_plan_exercise_id)
        metadata = snap.replacement_context
        old = next((r for r in loaded_rows if r.client_uuid==uuid or snap.server_id==r.id),None)
        if plan_slot and not metadata and (old is None or old.source_plan_exercise_id is None):
            matches=list((await db.scalars(select(WorkoutPlanExercise).where(
                WorkoutPlanExercise.plan_id==workout.plan_id,WorkoutPlanExercise.exercise_id==snap.exercise_id))).all())
            if len(matches)!=1 or matches[0].id!=plan_slot.id:
                conflict('Plan slot cannot be confirmed unambiguously')
        if metadata:
            if any(other.client_uuid != uuid and other.exercise_id == snap.exercise_id for other in final.values()):
                conflict('Duplicate replacement candidate')
            saved = ledger.get(metadata.get('operation_id'))
            if not saved or saved['operation'] != metadata or saved['result']['target_session_exercise_uuid'] != uuid or metadata['target_exercise_id'] != snap.exercise_id:
                conflict('Unproven assignment')
            if snap.source_plan_exercise_id != saved['operation'].get('source_plan_exercise_id'):
                conflict('Target plan provenance differs from the confirmed source')
            old_revision = (old.replacement_context or {}).get('assignment_revision',0) if old else 0
            if metadata['assignment_revision'] < old_revision:
                conflict('Stale assignment revision')
            if metadata['assignment_revision'] > old_revision:
                if old and any(factual(row_dict(s)) for s in old.sets):
                    conflict('Cannot reassign recorded facts')
                from pydantic import TypeAdapter
                from api.schemas.sync import SyncPrescriptionSnapshot
                from api.services.progression.metric_types import MetricPrescription
                expected = saved['assignment']['prescription']
                if expected is not None:
                    expected = TypeAdapter(MetricPrescription | SyncPrescriptionSnapshot).validate_python(expected).model_dump(mode='json')
                if snap.target_sets != saved['assignment']['target_sets'] or (snap.prescription.model_dump(mode='json') if snap.prescription else None) != expected:
                    conflict('Shown assignment changed')
            validated[uuid] = metadata
        elif old and old.replacement_context and old.exercise_id != snap.exercise_id:
            conflict('Replacement metadata required')
    workout.replacement_operations = ledger or None
    return validated


def admits_manual_projection(fresh, submitted, profile):
    """Fill only missing positions; keep the authoritative assignment and own targets."""
    from api.schemas.sync import SyncPrescriptionSnapshot
    from api.services.progression.metric_types import MetricPrescription
    if fresh == submitted:
        return True
    if fresh.get('basis') != 'manual_required':
        return False
    if {k:v for k,v in fresh.items() if k!='prescription'} != {k:v for k,v in submitted.items() if k!='prescription'}:
        return False
    raw=submitted.get('prescription')
    if not raw or not fresh.get('range') or fresh.get('target_rir') is None:
        return False
    typed=raw.get('scheme')=='metric_position'
    model=MetricPrescription if typed else SyncPrescriptionSnapshot
    try:
        prescription=model.model_validate(raw).model_dump(mode='json')
    except ValueError:
        return False
    old=fresh.get('prescription') or {}
    rows=prescription['sets']; previous=old.get('sets',[])
    if len(rows)!=fresh['target_sets']:
        return False
    r=fresh['range']; low=r.get('minimum',r.get('rep_min')); high=r.get('maximum',r.get('rep_max'))
    if typed:
        if prescription['range']!=r or prescription['target_rir']!=fresh['target_rir'] or prescription['reason_code']!='no_basis':
            return False
    elif prescription['scheme']!=(fresh['scheme'] or 'double') or prescription['reason_code']!='manual' or prescription['basis']!={'exercise_id':fresh['exercise_id']}:
        return False
    if not typed and (prescription['engine_version']!=1 or prescription['provisional'] or prescription['reason_text'] or prescription['volume_delta']!=0 or prescription['volume_reason_code'] is not None or prescription['volume_reason_text'] is not None):
        return False
    for i,row in enumerate(rows,1):
        prior=next((v for v in previous if v.get('working_ordinal' if typed else 'set_number')==i),None)
        if row.get('working_ordinal' if typed else 'set_number')!=i:
            return False
        if prior and (prior.get('target') if typed else prior.get('weight_kg') is not None):
            if row!=prior:return False
            continue
        if typed:
            target=row['target']
            if not target or target['metric']!=fresh['metric'] or target['target_rir']!=fresh['target_rir'] or target['value']<low or high is not None and target['value']>high:
                return False
            if target['load']['mode'] not in (profile or {}).get('allowed_modes',[]) or row['reason_code']!='no_basis' or row['misses']!=0:
                return False
        elif row['weight_kg'] is None or row['rep_min']!=low or row['rep_max']!=high or row['rir']!=fresh['target_rir'] or row['kind']!='normal':
            return False
    return True


async def apply_session_replacement(db, owner_id, request: ApplySessionReplacementRequest) -> ReplacementResult:
    try:
        return await _apply_session_replacement(db,owner_id,request)
    except (KeyError,TypeError,ValueError) as error:
        raise HTTPException(409,'Invalid replacement request') from error


async def _apply_session_replacement(db, owner_id, request):
    """Fresh online apply shares the durable sync validator and transaction."""
    from uuid import uuid4
    from sqlalchemy.orm import selectinload
    from api.services.models import WorkoutSession, WorkoutSessionExercise
    from api.schemas.sync import SyncWorkoutSnapshot, SyncExerciseSnapshot
    from api.services.replacements.assignment import preview_replacement
    from api.routers.sync import _apply_snapshot
    identity = WorkoutSession.id==request['session_id'] if request.get('session_id') is not None else WorkoutSession.client_uuid==request.get('workout_uuid')
    workout_uuid=await db.scalar(select(WorkoutSession.client_uuid).where(identity,WorkoutSession.app_user_id==owner_id))
    if workout_uuid is None:
        raise HTTPException(409,'Sync the workout identity before applying a replacement')
    await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),{'key':f'{owner_id}:{workout_uuid}'})
    workout = (await db.scalars(select(WorkoutSession).where(identity,
        WorkoutSession.app_user_id==owner_id).with_for_update().options(
        selectinload(WorkoutSession.exercises).selectinload(WorkoutSessionExercise.sets)))).first()
    if workout is None:
        raise HTTPException(404,'Workout not found')
    op = request.get('operation') or {}
    original = {k:request[k] for k in ('operation','assignment','context','local_revision')}
    if 'selection_source' in request:
        original['selection_source'] = request['selection_source']
    replay_payload = json.dumps(original,sort_keys=True,separators=(',',':'))
    saved = (workout.replacement_operations or {}).get(op.get('operation_id'))
    if saved:
        if saved['request_payload'] != replay_payload:
            conflict('Operation payload changed')
        return saved['result']
    if workout.status != 'active' or op.get('expected_workout_version') != workout.sync_version:
        conflict('Workout changed')
    source = next((r for r in workout.exercises if (r.id==request['session_ex_id'] if request.get('session_ex_id') is not None else r.client_uuid==op.get('source_session_exercise_uuid'))),None)
    if source is None or source.client_uuid != op.get('source_session_exercise_uuid'):
        raise HTTPException(404,'Source row not found')
    fresh = await preview_replacement(db,owner_id,{**request,'active_snapshot':None,
        'workout_uuid':workout.client_uuid,'source_session_exercise_uuid':source.client_uuid,
        'source_exercise_id':source.exercise_id,'candidate_exercise_id':op['target_exercise_id'],
        'accepted_structure':request['context'].get('assignment_environment',{}).get('replacement_structure'),
        'context_as_of':request['context']['as_of'],'expected_context_fingerprint':op['context_fingerprint']})
    candidate = await _owned_exercise(db,owner_id,op['target_exercise_id'])
    if fresh['context_fingerprint'] != op['context_fingerprint'] or not admits_manual_projection(fresh['assignment'], request['assignment'], candidate.tracking_profile):
        conflict('Replacement preview changed')
    # Manual band targets are owner-bound just like ordinary P1-11 writes.
    if (request['assignment'].get('prescription') or {}).get('scheme') == 'metric_position':
        from api.schemas.exercise_tracking import TrackingLoad
        from api.services.bands import validate_band_snapshot
        for position in request['assignment']['prescription']['sets']:
            target = position.get('target')
            if target:
                load = TrackingLoad.model_validate(target['load'])
                if load.band:
                    await validate_band_snapshot(db, owner_id, load.band)
    rows=[]
    for r in workout.exercises:
        value=row_dict(r)
        value.update(server_id=r.id,sets=[{**row_dict(s),'server_id':s.id} for s in r.sets])
        # Sync expects parent UUIDs, not server foreign keys.
        by_id={s.id:s.client_uuid for s in r.sets}
        for fact in value['sets']:
            fact['parent_client_uuid']=by_id.get(fact.get('parent_set_id'))
        rows.append(SyncExerciseSnapshot.model_validate(value).model_dump(mode='json'))
    source_snap=next(r for r in rows if r['server_id']==source.id)
    evidence=deepcopy(source_snap)
    has_facts=bool(evidence.get('skip_remaining')) or any(factual(s) for s in evidence['sets'])
    target=deepcopy(source_snap)
    if has_facts:
        target.update(client_uuid=str(uuid4()),server_id=None,order_index=source.order_index+1)
        for r in rows:
            if r['order_index']>source.order_index:r['order_index']+=1
        rows.append(target)
    else:
        rows[rows.index(source_snap)]=target
    assignment=request['assignment']
    # Execution slots belong to the source identity, just like recorded facts.
    # Retained source rows keep their bindings; the target starts without them.
    target.update(skip_remaining=False,execution_state=None,exercise_id=op['target_exercise_id'],replacement_context=op,target_sets=assignment['target_sets'],
        prescription=assignment['prescription'],live_prescription=None,tracking_defaults=None,
        analytics_load_defaults=None,active_load_mode=None,active_setup_id=None,warmup_group=None,
        recommended_weight=None,recommended_rir=assignment['target_rir'],recommended_rep_min=None,recommended_rep_max=None,
        sets=[])
    if assignment.get('range') and 'rep_min' in assignment['range']:
        target.update(recommended_rep_min=assignment['range']['rep_min'],recommended_rep_max=assignment['range'].get('rep_max'))
    result=dict(status='added' if has_facts else 'replaced',target_session_exercise_uuid=target['client_uuid'],
        remaining_sets=assignment['target_sets'],session_applied=True,plan_status='not_requested')
    record={**original,'source':evidence,'result':result,'request_payload':replay_payload}
    value=row_dict(workout)
    value.update(server_id=workout.id,base_version=workout.sync_version,exercises=rows,replacement_operations=[record])
    await _apply_snapshot(db,owner_id,SyncWorkoutSnapshot.model_validate(value))
    return result
