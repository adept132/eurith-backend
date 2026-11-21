from dataclasses import replace

import pytest

from api.services.progression import params
from api.services.progression.metrics import e1rm
from api.services.progression.schemes import double, fixed_increment
from api.services.progression.state import evaluate
from api.services.progression.types import ExerciseHistory, Prescription, ProgressionState, SchemeContext, SessionFact, SetFact, SetPrescription


def context(facts, reps=10):
    prior = Prescription('fixed_increment', tuple(SetPrescription(i+1, s.weight_kg, s.reps, s.reps, s.rir) for i,s in enumerate(facts)), 'progressed', 'previous')
    return SchemeContext(ExerciseHistory(1, (SessionFact(1,None,prior,tuple(facts)),)), ProgressionState(), None,
                         len(facts), reps,reps,params.REP_SOURCE_USER,2,equipment=('barbell',))


def test_fixed_selected_reps_convert_each_coupled_observation():
    facts=[SetFact(1,80,5,2),SetFact(2,60,12,2)]
    p=fixed_increment.plan(context(facts))
    assert [s.weight_kg for s in p.sets] == [70,62.5]
    for row,fact in zip(p.sets,facts):
        assert e1rm(row.weight_kg,row.rep_min,row.rir) <= e1rm(fact.weight_kg,fact.reps,fact.rir)+.01


def test_double_does_not_attach_light_set_reps_to_max_weight():
    c=replace(context([SetFact(1,80,8,2),SetFact(2,60,10,2)]),rep_min=8,rep_max=12)
    old=replace(c.history.sessions[0].prescription,sets=(SetPrescription(1,80,8,12,2),SetPrescription(2,60,8,12,2)))
    c=replace(c,history=ExerciseHistory(1,(replace(c.history.sessions[0],prescription=old),)))
    p=double.plan(c)
    assert [(s.weight_kg,s.rep_min) for s in p.sets] == [(80,9),(60,11)]


def test_double_rebases_load_when_selected_exact_reps_increase():
    c=context([SetFact(1,80,5,2)],reps=12)
    row=double.plan(c).sets[0]
    assert row.rep_min == row.rep_max == 12
    assert row.weight_kg <= 67.5


def test_hold_keeps_valid_pound_derived_canonical_load():
    c=replace(context([SetFact(1,77.1,10,2)],reps=10),equipment=('block_machine',))
    # The prescription should not invent a heavier kg-grid load from a 170 lb observation.
    old=replace(c.history.sessions[0].prescription,sets=(SetPrescription(1,77.1,8,12,2),))
    c=replace(c,history=ExerciseHistory(1,(replace(c.history.sessions[0],prescription=old),)))
    row=double.plan(replace(c,rep_min=8,rep_max=12)).sets[0]
    assert row.weight_kg == 77.1


def test_original_goal_requires_prescribed_rir_too():
    target=Prescription('double',(SetPrescription(1,22,9,9,2),),'progressed','previous')
    outcome=evaluate(target,[SetFact(1,22,9,1)],2.5)
    assert not outcome.original_goal_met


def test_original_goal_requires_full_selected_repetitions():
    target=Prescription('double',(SetPrescription(1,22,9,9,2),),'progressed','previous')
    outcome=evaluate(target,[SetFact(1,22,8,1)],2.5)
    assert not outcome.original_goal_met

def test_engine_hold_does_not_undo_selected_dose_conversion():
    from api.services.progression.engine import plan_exercise
    facts=[SetFact(1,80,4,2),SetFact(2,60,7,2)]
    c=context(facts,reps=12)
    old=replace(c.history.sessions[0].prescription,sets=(SetPrescription(1,80,5,5,2),SetPrescription(2,60,8,8,2)))
    c=replace(c,history=ExerciseHistory(1,(SessionFact(1,None,old,tuple(facts)),)))
    p=plan_exercise(c,override='fixed_increment')
    assert p.sets[0].weight_kg <= 65
    assert p.sets[1].weight_kg <= 52.5


def test_fixed_completion_cannot_advance_after_rir_shortfall():
    facts=[SetFact(1,60,5,1)]
    c=context(facts,reps=5)
    old=replace(c.history.sessions[0].prescription,sets=(SetPrescription(1,60,5,5,2),))
    c=replace(c,history=ExerciseHistory(1,(SessionFact(1,None,old,tuple(facts)),)))
    assert fixed_increment.plan(c).sets[0].weight_kg == 60

def test_double_ceiling_does_not_advance_a_lighter_actual_than_shown():
    from api.services.progression.engine import plan_exercise
    facts=[SetFact(1,80,12,2),SetFact(2,60,12,2)]
    c=context(facts,reps=8)
    target=Prescription('double',(SetPrescription(1,80,8,12,2),SetPrescription(2,80,8,12,2)),'progressed','previous')
    c=replace(c,rep_max=12,rep_range_source=params.REP_SOURCE_FALLBACK,history=ExerciseHistory(1,(SessionFact(1,None,target,tuple(facts)),)))
    p=plan_exercise(c,override='double')
    assert [row.weight_kg for row in p.sets] == [80,60]
    assert 'advanced_by_step' not in p.basis

def test_saved_user_rep_range_can_still_advance_at_its_ceiling():
    facts=[SetFact(1,80,12,2),SetFact(2,60,12,2)]
    c=context(facts,reps=8)
    target=Prescription('double',(SetPrescription(1,80,8,12,2),SetPrescription(2,60,8,12,2)),'progressed','previous')
    c=replace(c,rep_max=12,history=ExerciseHistory(1,(SessionFact(1,None,target,tuple(facts)),)))
    p=double.plan(c)
    assert [row.weight_kg for row in p.sets] == [82.5,62.5]
    assert [row.rep_min for row in p.sets] == [8,8]

def test_unchanged_exact_picker_overshoot_can_progress():
    facts=[SetFact(1,80,12,2)]
    c=context(facts,reps=8)
    target=Prescription('double',(SetPrescription(1,80,8,8,2),),'progressed','previous')
    c=replace(c,history=ExerciseHistory(1,(SessionFact(1,None,target,tuple(facts)),)))
    p=double.plan(c)
    assert p.sets[0].weight_kg == 82.5
    assert p.sets[0].rep_min == 8

def test_original_goal_requires_concrete_shown_reps_within_displayed_range():
    from api.services.progression.repository import _parse_shown_reps
    snapshot=dict(set_number=1,weight_kg=22,rep_min=7,rep_max=9,rir=2,kind='normal',execution={'suggested_reps':9})
    selected=_parse_shown_reps(snapshot)
    assert selected == 9
    target=SetPrescription(1,22,7,9,2)
    prescription=Prescription('double',(target,),'progressed','previous')
    fact=SetFact(1,22,8,2,shown_target=target,shown_reps=selected)
    assert not evaluate(prescription,[fact],2.5).original_goal_met
    assert evaluate(prescription,[replace(fact,reps=9)],2.5).original_goal_met


@pytest.mark.parametrize('selected',[None,True,0,6,10,8.5,'9',float('inf')])
def test_invalid_concrete_shown_reps_fall_back_to_saved_range(selected):
    from api.services.progression.repository import _parse_shown_reps
    snapshot=dict(set_number=1,weight_kg=22,rep_min=7,rep_max=9,rir=2,kind='normal',execution={'suggested_reps':selected})
    assert _parse_shown_reps(snapshot) is None

def test_original_goal_concrete_field_is_not_the_range_floor():
    target=SetPrescription(1,22,7,9,2)
    prescription=Prescription('double',(target,),'progressed','previous')
    fact=SetFact(1,22,8,2,shown_target=target,shown_reps=9)
    assert not evaluate(prescription,[fact],2.5).original_goal_met

def test_concrete_goal_survives_interleaved_warmup_coordinates():
    goal=SetPrescription(1,22,7,9,2)
    prescription=Prescription('double',(goal,),'progressed','previous')
    fact=SetFact(3,22,8,2,shown_target=replace(goal,set_number=3),shown_reps=9,working_ordinal=1)
    assert not evaluate(prescription,[fact],2.5).original_goal_met