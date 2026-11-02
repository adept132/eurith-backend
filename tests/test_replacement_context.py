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

def test_pain_only_and_unknown_annotation():
    assert pain_for_exercise(exercise(),{},known=False)=='unknown'
    assert pain_for_exercise(exercise(),{},known=True)=='ok'
    assert pain_for_exercise(exercise(),{'chest':1},known=True)=='limit'
    assert pain_for_exercise(exercise('unknown'),{},known=True)=='unknown'
