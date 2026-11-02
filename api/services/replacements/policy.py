"""Pure policy. Completed counts never establish progression eligibility."""
import json
import math
from collections.abc import Sequence
from api.schemas.replacements import P116_RULES_VERSION, WorkingFact, ReplacementContext, ReplacementCandidateDecision
from api.services.exercise_tracking.replacements import replacement_score
from api.services.progression.params import LAYOFF_SOFT_DAYS

def history_policy() -> dict:
    return {'rules_version': P116_RULES_VERSION, 'history_window_days': LAYOFF_SOFT_DAYS}

def normalize_working_fact(raw: dict) -> WorkingFact:
    """Single projection: P1-11 result.state wins over legacy completion."""
    result = raw.get('result') or (raw.get('performance_snapshot') or raw.get('tracking_snapshot') or {}).get('result') or {}
    state = result.get('state', raw.get('state'))
    if state is None:
        state = 'performed' if raw.get('is_completed') is True else 'pending'
    if state not in ('pending', 'performed', 'skipped'):
        raise ValueError('invalid working fact state')
    if not isinstance(raw.get('client_uuid'), str) or not raw['client_uuid']:
        raise ValueError('working fact identity required')
    extra = raw.get('execution_extra') is True or ((raw.get('shown_target_snapshot') or {}).get('execution') or {}).get('extra') is True
    return {'client_uuid':raw['client_uuid'], 'set_type':raw.get('set_type', 'working'),
            'parent_client_uuid':raw.get('parent_client_uuid'), 'state':state,
            'has_manual_input':raw.get('has_manual_input', False), 'anomalous':raw.get('anomalous', False),
            **({'execution_extra':True} if extra else {})}

def remaining_working_sets(planned: int, facts: Sequence[WorkingFact]) -> int:
    if type(planned) is not int or not 0 <= planned <= 1_000_000_000:
        raise ValueError('valid planned count required')
    unique = {}
    for fact in facts:
        fact = normalize_working_fact(fact)
        key = fact['client_uuid']
        if key in unique and unique[key] != fact:
            raise ValueError('contradictory working fact identity')
        unique[key] = fact
    performed = sum(f['state']=='performed' and f['set_type']!='warmup' and not f['parent_client_uuid'] and not f.get('execution_extra') for f in unique.values())
    return max(0, planned-performed)

_FIELDS = ('rules_version','owner_scope','source_exercise_id','source_session_exercise_uuid','context_kind','slot','inventory_revision','catalog_revision','observation_revision','history_revision','active_facts_revision','as_of','completeness','pain_by_exercise','fatigued_muscles','history_by_exercise','history_window_days','favorite_exercise_ids')

def _canonical(value):
    if value is None or isinstance(value, (str, bool)):
        return value
    if type(value) in (int, float):
        if math.isfinite(value) and int(value) == value and abs(value) <= 9_007_199_254_740_991:
            return {'$number':str(int(value))}
        scaled = value*1_000_000
        if not math.isfinite(value) or abs(value)>1_000_000_000 or abs(scaled-round(scaled))>0.000001:
            raise ValueError('fingerprint number outside wire precision')
        return {'$number':format(value, '.6f').rstrip('0').rstrip('.')}
    if hasattr(value, 'model_dump'):
        value = value.model_dump(mode='json')
    if isinstance(value, dict):
        return {k:_canonical(value[k]) for k in sorted(value)}
    if isinstance(value, (tuple,list)):
        return [_canonical(v) for v in value]
    raise ValueError('non-serializable context')

def context_fingerprint(context: ReplacementContext) -> str:
    """Canonical ASCII JSON, synchronous in RN too; not a security signature.

    Set-like arrays are sorted; all other arrays preserve order. Apply must
    independently rebuild authorized context. Numbers use normalized decimals.
    """
    fields = {k:context.get(k) for k in _FIELDS}
    for key in ('assignment_environment','readiness','readiness_checkin_uuid'):
        if context.get(key) is not None:
            fields[key]=context[key]
    slot = fields['slot']
    if isinstance(slot, dict):
        slot = dict(slot)
        if not slot.get('volume_adapted'):
            slot.pop('volume_adapted', None)
        range_value = slot.get('range')
        if hasattr(range_value, 'model_dump'):
            range_value = range_value.model_dump(mode='json')
        if isinstance(range_value, dict) and 'minimum' in range_value and 'increment' in range_value:
            # TrackingRange.maximum is optional locally and defaults to None on wire.
            # Copy only the known range; legacy rep_min/rep_max keeps its own shape.
            slot['range'] = {**range_value, 'maximum':range_value.get('maximum')}
        fields['slot'] = slot
    for k in ('completeness','fatigued_muscles','favorite_exercise_ids'):
        fields[k] = sorted(set(fields[k] or []))
    return json.dumps(_canonical(fields), ensure_ascii=True, separators=(',', ':'))

def rank_candidate(source, candidate, context: ReplacementContext) -> ReplacementCandidateDecision:
    key = str(candidate['id'])
    pain = context.get('pain_by_exercise', {}).get(key, 'unknown')
    if pain not in ('ok','caution','limit','unknown'):
        raise ValueError('invalid pain')
    roles = candidate.get('muscle_roles')
    fatigue = {m:(roles.get(m, 'none') if roles is not None else 'unknown') for m in sorted(set(context.get('fatigued_muscles', [])))}
    if any(r not in ('none','secondary','main','unknown') for r in fatigue.values()):
        raise ValueError('invalid muscle role')
    histories = context.get('history_by_exercise', {})
    days = histories.get(key)
    window = context.get('history_window_days')
    if (bool(histories) if window is None else type(window) is not int or window <= 0):
        raise ValueError('history window required')
    if days is not None and (type(days) not in (int,float) or not math.isfinite(days) or days<0):
        raise ValueError('invalid history age')
    history = 'unknown' if window is None or key not in histories else 'none' if days is None else 'recent' if days <= window else 'old'
    reasons = list(context.get('completeness', []))
    if pain == 'unknown': reasons.append('pain_incomplete')
    if pain == 'limit': reasons.append('pain_limit')
    if pain == 'caution': reasons.append('pain_caution')
    if 'unknown' in fatigue.values(): reasons.append('muscle_profile_incomplete')
    if history == 'unknown': reasons.append('history_incomplete')
    if candidate.get('eligible') is False: reasons.append('unavailable')
    return {'exercise_id':candidate['id'], 'eligible':pain!='limit' and candidate.get('eligible') is not False,
            'pain':pain, 'match_score':replacement_score(source,candidate).total, 'fatigue_roles':fatigue,
            'history':history, 'reason_codes':sorted(set(reasons)), 'context_fingerprint':context_fingerprint(context)}

def rank_candidates(source, candidates, context: ReplacementContext) -> list[ReplacementCandidateDecision]:
    def sort_key(pair):
        c,d = pair
        roles = list(d['fatigue_roles'].values())
        return ({'ok':0,'caution':1,'unknown':2,'limit':3}[d['pain']], -d['match_score'],
                sum(r in ('main','unknown') for r in roles), roles.count('secondary'),
                {'recent':0,'old':1,'none':2,'unknown':3}[d['history']],
                0 if c['id'] in context.get('favorite_exercise_ids', []) else 1, c.get('name',''), c['id'])
    pairs = [(c,rank_candidate(source,c,context)) for c in candidates]
    return [d for c,d in sorted(pairs,key=sort_key) if d['eligible']]
