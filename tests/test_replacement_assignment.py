import copy
import json
from pathlib import Path
from dataclasses import replace
import pytest
from api.services.progression.types import ExerciseHistory, SchemeContext, ProgressionState, SessionFact, SetFact, SetPrescription, Prescription

F=json.loads((Path(__file__).parent/'fixtures/p116_replacements.json').read_text())

def inputs():
    context=copy.deepcopy(F['context'])
    slot=dict(context['slot'],range={'rep_min':6,'rep_max':8},target_rir=0,inherited_scheme='fixed_increment')
    context['slot']=slot
    ctx=SchemeContext(ExerciseHistory(2),ProgressionState(),None,4,10,12,'fallback',3)
    return ctx,slot,context

def test_no_history_preserves_slot_without_source_weight():
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs()
    got=assignment_from_context(ctx,2,slot,context)
    assert got['basis']=='manual_required'
    assert got['range']==slot['range'] and got['target_rir']==0 and got['target_sets']==2

def test_zero_quota_is_never_default_three():
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs(); slot['remaining_sets']=0
    got=assignment_from_context(ctx,2,slot,context)
    assert got['target_sets']==0 and got['prescription'] is None

def test_new_explicit_scheme_wins_and_old_range_misses_do_not_reduce_strength():
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs()
    old=Prescription('double',(SetPrescription(1,40,10,12,3),),'first_miss','')
    sessions=tuple(SessionFact(i,None,old,(SetFact(1,40,7,2),)) for i in range(3))
    ctx=replace(ctx,history=ExerciseHistory(2,sessions))
    got=assignment_from_context(ctx,2,slot,context,explicit_scheme='double')
    assert got['scheme']=='double' and got['basis']=='own_history'
    assert len(got['prescription']['sets'])==2
    assert all(s['rir']==0 and 6<=s['rep_min']<=8 for s in got['prescription']['sets'])
    assert got['prescription']['reason_code'] not in ('plateau','repeat_miss','stall')

@pytest.mark.parametrize('has_session_prescription',[False,True])
def test_incompatible_per_set_shown_targets_reset_independently(has_session_prescription):
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs()
    old_target=SetPrescription(1,40,10,12,3)
    current=Prescription('double',(SetPrescription(1,40,6,8,0),),'no_available_step','',basis={'rep_range':[6,8]}) if has_session_prescription else None
    facts=tuple(SessionFact(i,None,current,(SetFact(1,40,7,2,shown_target=old_target),)) for i in range(3))
    got=assignment_from_context(replace(ctx,history=ExerciseHistory(2,facts)),2,slot,context,explicit_scheme='double')
    clean=tuple(replace(s,sets=tuple(replace(f,shown_target=None) for f in s.sets)) for s in facts)
    expected=assignment_from_context(replace(ctx,history=ExerciseHistory(2,clean)),2,slot,context,explicit_scheme='double')
    assert expected['prescription']['sets'][0]['weight_kg']==40
    assert got==expected

def test_incompatible_initial_prescription_is_reset_independently():
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs()
    current=Prescription('double',(SetPrescription(1,40,8,8,0),),'no_available_step','',basis={'rep_range':[6,8]})
    old=Prescription('double',(SetPrescription(1,5,1,1,0),),'no_available_step','')
    facts=tuple(SessionFact(i,None,current,(SetFact(1,40,7,2),),initial_prescription=old) for i in range(3))
    got=assignment_from_context(replace(ctx,history=ExerciseHistory(2,facts)),2,slot,context,explicit_scheme='double')
    expected=assignment_from_context(replace(ctx,history=ExerciseHistory(2,tuple(replace(s,initial_prescription=None) for s in facts))),2,slot,context,explicit_scheme='double')
    assert expected['prescription']['sets'][0]['weight_kg']==35
    assert got==expected

@pytest.mark.parametrize('old_scheme,old_range,expected_weight',[
    ('fixed_increment',[6,8],40),
    ('double',[6,10],40),
    ('double',[6,8],35),
])
def test_shown_comparison_requires_compatible_known_parent(old_scheme,old_range,expected_weight):
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs()
    shown=SetPrescription(1,40,8,8,0)
    parent=Prescription(old_scheme,(shown,),'no_available_step','',basis={'rep_range':old_range})
    sessions=tuple(SessionFact(i,None,parent,(SetFact(1,40,7,2,shown_target=shown),)) for i in range(3))
    got=assignment_from_context(replace(ctx,history=ExerciseHistory(2,sessions)),2,slot,context,explicit_scheme='double')
    assert got['prescription']['sets'][0]['weight_kg']==expected_weight
    assert got['prescription']['scheme']=='double' and got['basis']=='own_history'
    assert sessions[0].sets[0].shown_target==shown  # adapter leaves saved facts untouched

def test_already_adapted_volume_not_trimmed_again():
    from api.services.replacements.assignment import assignment_from_context
    ctx,slot,context=inputs(); slot.update(remaining_sets=4,volume_adapted=True)
    ctx=replace(ctx,history=ExerciseHistory(2,(SessionFact(1,None,None,(SetFact(1,40,8,2),)),)),readiness_level='caution',readiness_source='global')
    got=assignment_from_context(ctx,2,slot,context)
    assert len(got['prescription']['sets'])==4
    slot['volume_adapted']=False
    assert len(assignment_from_context(ctx,2,slot,context)['prescription']['sets'])==3

def test_unknown_quota_requires_input_not_zero():
    from api.services.replacements.assignment import assignment_from_context
    from fastapi import HTTPException
    ctx,slot,context=inputs();slot['remaining_sets']=None
    with pytest.raises(HTTPException) as exc: assignment_from_context(ctx,2,slot,context)
    assert exc.value.status_code==422 and exc.value.detail['code']=='slot_incomplete'

def test_open_amrap_range_and_rir_zero_are_preserved():
    from api.services.replacements.assignment import assignment_from_context
    from api.services.replacements.context import slot_from_row
    from types import SimpleNamespace
    ctx,slot,context=inputs()
    slot.update(range={'rep_min':6,'rep_max':None})
    got=assignment_from_context(ctx,2,slot,context)
    assert got['range']==slot['range'] and got['target_rir']==0
    assert got['basis']=='manual_required'
    source=slot_from_row({'target_sets':4,'sets':[],'prescription':{'sets':[{'rep_min':6,'rep_max':None,'rir':0,'kind':'amrap'}]}},SimpleNamespace(tracking_profile=None))
    assert source['range']=={'rep_min':6,'rep_max':None} and source['target_rir']==0

def test_classic_history_rejects_old_metric_and_foreign_physical_setup():
    from api.services.replacements.assignment import classic_fact_compatible
    from types import SimpleNamespace as NS
    assert classic_fact_compatible(NS(performance_snapshot=None,load_mode=None),None)
    assert not classic_fact_compatible(NS(performance_snapshot={'profile':{'metric':'seconds'},'result':{'state':'performed','load':{'mode':'external_weight'}}},load_mode=None),None)
    assert not classic_fact_compatible(NS(performance_snapshot=None,load_mode='stack'),None)

METRIC=json.loads((Path(__file__).parent/'fixtures/p111_tracking_golden.json').read_text())['progression']
@pytest.mark.parametrize('case',[c for c in METRIC if (c['context']['profile']['metric']!='reps' or c['context']['profile']['load_family']!='external') and not c['context'].get('retained_targets')],ids=lambda c:c['name'])
def test_metric_assignment_dispatches_own_positions(case):
    from api.services.replacements.assignment import assignment_from_context
    from api.services.progression.metric_types import MetricContext
    ctx,slot,context=inputs();mc=MetricContext.model_validate(case['context'])
    slot.update(remaining_sets=1,metric=mc.profile.metric,range=mc.range.model_dump(),target_rir=mc.target_rir)
    got=assignment_from_context(replace(ctx,metric_context=mc),2,slot,context)
    first=got['prescription']['sets'][0]
    assert (first['target']['value'] if first['target'] else None)==case['expected']['value']

def test_changed_metric_range_cannot_replay_old_two_miss_reduction():
    from api.services.replacements.assignment import assignment_from_context
    from api.services.progression.metric_types import MetricContext
    case=next(c for c in METRIC if c['name']=='two_misses')
    mc=MetricContext.model_validate(case['context']);ctx,slot,context=inputs()
    original=mc.history[-1].snapshot.target
    slot.update(remaining_sets=1,metric=mc.profile.metric,range=dict(minimum=1,maximum=100,increment=1),target_rir=mc.target_rir)
    got=assignment_from_context(replace(ctx,metric_context=mc),2,slot,context)
    first=got['prescription']['sets'][0]
    assert first['target']['value']==original.value and first['misses']==0

def test_volume_flag_false_fingerprints_like_absent():
    from api.services.replacements.policy import context_fingerprint
    _,slot,context=inputs()
    original=context_fingerprint(context)
    slot['volume_adapted']=False
    assert context_fingerprint(context)==original

@pytest.mark.parametrize('key,value',[('assignment_environment',{'mesocycle_phase':2}),('readiness_checkin_uuid','linked'),('readiness',{'level':'limit'})])
def test_assignment_metadata_invalidates_fingerprint_but_null_equals_absent(key,value):
    from api.services.replacements.policy import context_fingerprint
    _,_,context=inputs();before=context_fingerprint(context)
    assert context_fingerprint({**context,key:None})==before
    assert context_fingerprint({**context,key:value})!=before
