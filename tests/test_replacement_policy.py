import copy
import json
from pathlib import Path
import pytest
from api.services.replacements.policy import remaining_working_sets, rank_candidate, rank_candidates, context_fingerprint, normalize_working_fact, history_policy
from api.schemas.exercise_tracking import TrackingRange

F = json.loads((Path(__file__).parent / 'fixtures/p116_replacements.json').read_text())

def test_nullable_unknown_history_window_does_not_classify_and_zero_still_rejects():
    for case in F['history_windows']:
        context={**F['context'],'history_window_days':case['window'],'history_by_exercise':case['history']}
        if case.get('error'):
            with pytest.raises(ValueError,match='history window required'):rank_candidate({}, {'id':2}, context)
        else:assert rank_candidate({}, {'id':2}, context)['history']==case['expected']

def test_shared_replacement_muscle_key_normalization():
    from api.services.muscle_keys import to_system_key
    for case in F['muscle_keys']:assert to_system_key(case['raw'])==case['expected']

def test_remaining_counts_performed_positions_even_anomalous_not_warmup_drop_pending_skipped():
    assert remaining_working_sets(4, F['facts']) == 2
    assert remaining_working_sets(4, F['facts'] + [{**F['facts'][0], 'client_uuid':'next'}]) == 1
    assert remaining_working_sets(4, F['facts'] + [F['facts'][0]]) == 2
    assert remaining_working_sets(0, F['facts']) == 0

@pytest.mark.parametrize('planned', [None, -1, 1.5, True, '4'])
def test_unknown_or_invalid_plan_requires_input(planned):
    with pytest.raises(ValueError): remaining_working_sets(planned, [])

def test_projection_prefers_p111_state_and_preserves_manual_pending():
    assert normalize_working_fact({'client_uuid':'x','set_type':'working','is_completed':True,'performance_snapshot':{'result':{'state':'skipped'}}})['state'] == 'skipped'
    assert normalize_working_fact({'client_uuid':'x','set_type':'working','is_completed':True,'result':{'state':'skipped'}})['state'] == 'skipped'
    assert normalize_working_fact({'client_uuid':'x','set_type':'working','is_completed':True})['state'] == 'performed'
    assert normalize_working_fact({'client_uuid':'x','set_type':'working','has_manual_input':True})['state'] == 'pending'

def test_shared_rank_order_and_permutation_invariance():
    for candidates in [F['candidates'], list(reversed(F['candidates']))]:
        assert [d['exercise_id'] for d in rank_candidates(F['source'], candidates, F['context'])] == F['expected_ids']
    assert rank_candidate(F['source'], F['candidates'][4], F['context'])['eligible'] is False
    assert rank_candidate({'action':'unknown'}, {'id':9,'action':'unknown'}, F['context'])['match_score'] == 0

def test_history_and_fatigue_unknown_stay_explicit():
    d = rank_candidate(F['source'], {'id':99}, F['context'])
    assert d['history'] == 'unknown'
    assert d['fatigue_roles'] == {'chest':'unknown'}
    assert 'history_incomplete' in d['reason_codes']
    assert history_policy()['history_window_days'] == 10

def test_fingerprint_stable_order_numeric_encoding_and_invalidated_context():
    ctx = F['context']; fingerprint = context_fingerprint(ctx)
    assert fingerprint == context_fingerprint(dict(reversed(list(ctx.items()))))
    other = copy.deepcopy(ctx); other['slot']['range']['minimum'] = 6.0
    assert fingerprint == context_fingerprint(other)
    for key, value in [('owner_scope','account:b'),('active_facts_revision','f2'),('pain_by_exercise',{'2':'limit'})]:
        assert fingerprint != context_fingerprint({**ctx,key:value})
    assert context_fingerprint({**ctx,'localized_name':'Ignored'}) == fingerprint

def test_conflicting_duplicate_identity_is_rejected():
    with pytest.raises(ValueError):
        remaining_working_sets(4, [F['facts'][0], {**F['facts'][0], 'state':'pending'}])

def test_missing_pain_and_history_differ_from_confirmed_clear_and_absent():
    unknown = rank_candidate(F['source'], {'id':99}, F['context'])
    known = rank_candidate(F['source'], {'id':99}, {**F['context'], 'pain_by_exercise':{'99':'ok'}, 'history_by_exercise':{'99':None}})
    assert unknown['pain'] == 'unknown' and 'pain_incomplete' in unknown['reason_codes']
    assert known['pain'] == 'ok' and known['history'] == 'none'
    assert 'history_incomplete' not in known['reason_codes']

def test_equal_roles_history_favorite_and_unicode_codepoint_ties():
    candidates = [{'id':i,'name':name,'muscle_roles':{'chest':'secondary'}} for i,name in [(10,'😀'),(11,'\ue000'),(12,'Same'),(13,'Same')]]
    ctx = {**F['context'], 'pain_by_exercise':{str(i):'ok' for i in range(10,14)}, 'history_by_exercise':{'10':1,'11':20,'12':None,'13':None},'favorite_exercise_ids':[13]}
    assert [d['exercise_id'] for d in rank_candidates({}, candidates, ctx)] == [10,11,13,12]
    ctx['history_by_exercise'] = {str(i):None for i in range(10,14)}
    ctx['favorite_exercise_ids'] = []
    assert [d['exercise_id'] for d in rank_candidates({}, candidates, ctx)] == [12,13,11,10]

def test_shared_fingerprint_vectors():
    for vector in F['fingerprints']:
        assert context_fingerprint(vector['context']) == vector['expected']

def test_open_range_maximum_omitted_null_and_tracking_model_have_same_fingerprint():
    omitted = {**F['context'], 'slot':{**F['context']['slot'], 'range':{'minimum':6, 'increment':1}}}
    explicit_null = {**omitted, 'slot':{**omitted['slot'], 'range':{'minimum':6, 'maximum':None, 'increment':1}}}
    model = {**omitted, 'slot':{**omitted['slot'], 'range':TrackingRange(minimum=6, increment=1)}}
    expected = context_fingerprint(explicit_null)
    assert context_fingerprint(omitted) == expected
    assert context_fingerprint(model) == expected
    assert 'maximum' not in omitted['slot']['range']

def test_legacy_rep_range_shape_is_preserved_in_fingerprint():
    ctx = {**F['context'], 'slot':{**F['context']['slot'], 'range':{'rep_min':6, 'rep_max':12}}}
    assert json.loads(context_fingerprint(ctx))['slot']['range'] == {'rep_min':{'$number':'6'},'rep_max':{'$number':'12'}}
