"""Coupled observations: a repetition count always belongs to its own load and RIR."""
from api.services.progression.types import SchemeContext, SetFact, SetPrescription
from api.services.progression.metrics import e1rm, weight_for_e1rm
from api.services.progression.rounding import round_weight
from api.services.progression.state import working_sets


def previous_observations(ctx: SchemeContext) -> list[SetFact]:
    for session in ctx.history.sessions:
        usable = [s for s in working_sets(session.sets, require_weight=False) if not s.is_anomalous]
        if usable:
            return sorted(usable, key=lambda s: (s.working_ordinal if s.working_ordinal is not None else s.set_number))
    return []


def weight_at_dose(ctx: SchemeContext, fact: SetFact, reps: int, rir: int) -> float | None:
    if fact.weight_kg is None:
        return None
    weight = float(fact.weight_kg)
    if reps == fact.reps and rir == fact.rir:
        # Keep canonical historical values, including safely floored pound loads.
        nearest = round_weight(ctx, weight)
        return weight if nearest is not None and abs(nearest-weight) <= .05 else nearest
    return round_weight(ctx, weight_for_e1rm(e1rm(weight, fact.reps, fact.rir), reps, rir), down=True)

def previous_target(ctx: SchemeContext, fact: SetFact) -> SetPrescription | None:
    for session in ctx.history.sessions:
        if fact not in session.sets:
            continue
        if fact.shown_target is not None:
            return fact.shown_target
        if session.prescription and session.prescription.sets:
            number = fact.prescription_set_number if fact.prescription_set_number is not None else fact.working_ordinal if fact.working_ordinal is not None else fact.set_number
            return next((s for s in session.prescription.sets if s.set_number == number), session.prescription.sets[-1])
        return None
    return None

def reached_previous_ceiling(ctx: SchemeContext, fact: SetFact, fallback_ceiling: int) -> bool:
    from api.services.progression import params
    target = previous_target(ctx, fact)
    ceiling = target.rep_max if target is not None and target.rep_max is not None else fallback_ceiling
    rir = target.rir if target is not None else ctx.target_rir
    return (fact.reps >= ceiling and fact.rir >= rir
            and (target is None or target.weight_kg is None
                 or fact.weight_kg is not None and fact.weight_kg >= target.weight_kg - params.GOAL_WEIGHT_TOLERANCE_KG))

def requested_exact_dose_changed(ctx: SchemeContext, fact: SetFact) -> bool:
    target = previous_target(ctx, fact)
    if target is None:
        return (fact.reps, fact.rir) != (ctx.rep_min, ctx.target_rir)
    return (target.rep_min, target.rep_max, target.rir) != (ctx.rep_min, ctx.rep_max, ctx.target_rir)