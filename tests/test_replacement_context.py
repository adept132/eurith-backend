from types import SimpleNamespace as NS
from api.services.replacements.context import exercise_projection, matches_source, slot_from_row, pain_for_exercise

def exercise(main='Грудь', secondary=(), action='push'):
    return NS(id=1,name='x',main_muscle_group=main,secondary_muscle_groups=secondary,action=action,vector=None,laterality=None,tracking_profile=None)

def test_normalization_and_unknown_profile():
    assert exercise_projection(exercise())['muscle_roles']=={'chest':'main'}
    assert exercise_projection(exercise(secondary=['unrecognized']))['muscle_roles'] is None

def test_mutual_overlap_requires_known_same_action():
    assert matches_source(exercise(),exercise('Трицепс',['Грудь']))
    assert not matches_source(exercise(),exercise('Трицепс',['Грудь'],'unknown'))

def test_slot_uses_row_quota_and_canonical_result():
    row=dict(target_sets=4,prescription={'scheme':'metric_position','range':{'minimum':20,'maximum':40,'increment':5},'target_rir':2,'sets':[{}, {}, {}, {}]},sets=[dict(client_uuid='a',is_completed=False,performance_snapshot={'result':{'state':'performed'}})])
    slot=slot_from_row(row,exercise('Грудь'))
    assert slot['remaining_sets']==3
    assert slot['range']['minimum']==20


def test_deployed_execution_quota_uses_shown_adaptation_then_final_replacement_count():
    row=dict(target_sets=3,prescription={'sets':[{}]},sets=[])
    assert slot_from_row(row,exercise())['remaining_sets']==1
    row.update(target_sets=2,replacement_context={'assignment_revision':1},live_prescription={'sets':[{}, {}, {}, {}]})
    assert slot_from_row(row,exercise())['remaining_sets']==2


def test_extra_performed_fact_is_retained_without_consuming_planned_remainder():
    from api.services.replacements.policy import normalize_working_fact, remaining_working_sets
    from api.services.replacements.service import factual
    extra=dict(client_uuid='extra',is_completed=True,shown_target_snapshot={'execution':{'extra':True}})
    normal=dict(client_uuid='planned',is_completed=True)
    assert factual(extra)
    assert remaining_working_sets(3,[normalize_working_fact(extra),normal])==2
    assert slot_from_row(dict(target_sets=3,sets=[extra,normal]),exercise())['remaining_sets']==2

def test_pain_only_and_unknown_annotation():
    assert pain_for_exercise(exercise(),{},known=False)=='unknown'
    assert pain_for_exercise(exercise(),{},known=True)=='ok'
    assert pain_for_exercise(exercise(),{'chest':1},known=True)=='limit'
    assert pain_for_exercise(exercise('unknown'),{},known=True)=='unknown'
