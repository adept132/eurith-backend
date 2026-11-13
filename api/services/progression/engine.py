"""Оркестратор движка прогрессии.

Порядок шагов (спеки P0-06 §5.4 и P0-07 §5.2):
  1) оценить факт прошлой сессии против её предписания;
  2) восстановить состояние из истории;
  3) выбрать схему;
  4) схема считает, КАК расти;
  5) общий слой решает, расти ли ВООБЩЕ (объективные правила);
  6) субъективный потолок — min() поверх результата таблицы;
  7) подрезка объёма по вердикту готовности.

Шаги 6 и 7 при readiness_source=None — тождественное преобразование:
это строгий инвариант, и он же делает безопасной офлайн-накладку.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Optional

from api.services.progression.reduction import apply_reduction, apply_readiness_cap
from api.services.progression.resolve import resolve_scheme
from api.services.progression.rounding import context_step_kg
from api.services.progression.schemes import plan_with
from api.services.progression.state import evaluate, rebuild_state
from api.services.progression.types import (
    Outcome,
    Prescription,
    SchemeContext,
)
from api.services.progression.volume import apply_volume_trim


def _latest_outcome(ctx: SchemeContext, step: float) -> Optional[Outcome]:
    """Вердикт по самой свежей сессии, в которой были рабочие подходы."""
    for session in ctx.history.sessions:
        outcome = evaluate(
            session.prescription, session.sets, step, session.initial_prescription
        )
        if outcome.status != "skipped":
            return outcome
    return None


def _last_session_skipped(ctx: SchemeContext, step: float) -> bool:
    """Самая свежая сессия была без залогированных рабочих подходов.

    Отдельно от _latest_outcome намеренно: тот пролистывает пропуски в
    поисках последней РЕЗУЛЬТАТИВНОЙ сессии, и менять его семантику ради
    одного правила нельзя — на нём стоят принятые тесты P0-06.
    """
    if not ctx.history.sessions:
        return False
    newest = ctx.history.sessions[0]
    return evaluate(
        newest.prescription, newest.sets, step, newest.initial_prescription
    ).status == "skipped"


def plan_exercise(
    ctx: SchemeContext,
    override: Optional[str] = None,
    provisional: bool = False,
) -> Prescription:
    """Предписание на упражнение. Единственная точка входа движка."""
    if ctx.metric_context is not None:
        from api.services.progression.dispatch import plan_tracking_exercise
        return plan_tracking_exercise(ctx, ctx.metric_context, override)
    if ctx.rep_max is None:
        # An explicitly open slot has no supported classic automatic target.
        # Preserve its structure for manual input instead of inventing a bound.
        from api.services.progression.types import SetPrescription
        return Prescription(resolve_scheme(ctx, override), tuple(
            SetPrescription(i + 1, None, ctx.rep_min, None, ctx.target_rir)
            for i in range(ctx.target_sets)), 'no_basis', '', basis={'rep_range': [ctx.rep_min, None]})
    step = context_step_kg(ctx)

    outcome = _latest_outcome(ctx, step)
    state = rebuild_state(ctx.history, step)
    enriched = replace(
        ctx,
        state=state,
        last_outcome=outcome,
        last_session_skipped=_last_session_skipped(ctx, step),
    )

    scheme = resolve_scheme(enriched, override)
    prescription = plan_with(scheme, enriched)
    prescription = apply_reduction(prescription, enriched)
    prescription = apply_readiness_cap(prescription, enriched)
    prescription = apply_volume_trim(prescription, enriched)

    # P0-11 §6.4: плановый диапазон нужен клиенту как пол недобора после
    # того, как внутрисессионная петля сдвинула вес. Через sets его не
    # достать: в основной ветке double.py sets[n].rep_min это prior + 1,
    # то есть цель роста, а не низ диапазона. Штампуем здесь, в одной
    # точке на все схемы, — по образцу basis["exercise_id"] в
    # persist_prescription. Пустое предписание не трогаем: его basis
    # никто не читает, а лишний ключ сломал бы тесты на равенство.
    if prescription.sets:
        basis = dict(prescription.basis)
        basis["rep_range"] = [ctx.rep_min, ctx.rep_max]
        if prescription.scheme == "fixed_increment":
            from api.services.progression.schemes.fixed_increment import increment_for
            anchor = prescription.basis.get("anchor_weight") or prescription.top_weight
            if anchor is not None:
                basis["intra_session_increment_kg"] = increment_for(enriched, anchor)
        elif prescription.scheme == "e1rm_factor":
            from api.services.progression.schemes.e1rm_factor import progression_factor_for
            basis["intra_session_factor"] = progression_factor_for(ctx.experience_level, ctx.settings)
        if ctx.history.source:
            basis["history_source"] = dict(ctx.history.source)
        prescription = replace(prescription, basis=basis)

    if provisional:
        prescription = replace(prescription, provisional=True)
    return prescription
