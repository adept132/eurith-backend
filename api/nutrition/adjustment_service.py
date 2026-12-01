from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.adjustment_models import NutritionAdjustmentDecision, adjustment_document
from api.nutrition.adjustments import DAY, VERSION, Assessment, Plan, Targets, adaptive_proposal, amount, weekly_proposal
from api.nutrition.admission import Account, fail
from api.nutrition.ledger import append_documents
from api.nutrition.models import NutritionDay, NutritionGoalRevision, NutritionMeal, NutritionMealLine


KINDS = ('adaptive', 'weekly')
OBSERVATION_DAYS = 14
HISTORICAL_ALLOCATION_DAYS = 7


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def known_decimal(raw) -> Decimal | None:
    try:
        parsed = Decimal(str(raw))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _program_zone(goal: NutritionGoalRevision) -> ZoneInfo | None:
    if goal.program is not None:
        try:
            return ZoneInfo(goal.program['timezone'])
        except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
            return None
    return None


def active_goal_on(goals: list[NutritionGoalRevision], day: date) -> NutritionGoalRevision | None:
    return next((goal for goal in goals if goal.effective_date <= day), None)


def applicable_weekly_targets(decision: NutritionAdjustmentDecision, goals: list[NutritionGoalRevision]):
    if decision.kind != 'weekly' or not decision.accepted:
        return
    for row in decision.proposal['targets']:
        day = date.fromisoformat(row['date'])
        goal = active_goal_on(goals, day)
        if goal is not None and goal.revision == decision.goal_revision:
            yield day, row


def _plan(goal: NutritionGoalRevision) -> Plan | None:
    program = goal.program
    if not program or program.get('applicability') != 'eligible' or _program_zone(goal) is None:
        return None
    rate = known_decimal(program.get('weekly_rate_pct'))
    floor = known_decimal(program.get('safety_floor_kcal'))
    phase = program.get('phase')
    if rate is None or floor is None or phase not in ('maintain', 'loss', 'gain'):
        return None
    return Plan(goal.revision, goal.effective_date, Targets(goal.kcal, goal.protein, goal.fat, goal.carb),
                phase, rate, floor)


async def _known_diary(db: AsyncSession, owner: int, first: date, today: date) -> dict[date, Decimal]:
    # Keep missing and unknown calories distinct from a positive observation or a measured zero.
    rows = await db.execute(select(NutritionMeal.diary_date, NutritionMealLine.snapshot).join(
        NutritionMealLine,
        (NutritionMealLine.app_user_id == NutritionMeal.app_user_id) & (NutritionMealLine.meal_id == NutritionMeal.id),
    ).join(NutritionDay,
           (NutritionDay.app_user_id == NutritionMeal.app_user_id) & (NutritionDay.diary_date == NutritionMeal.diary_date),
           ).where(NutritionMeal.app_user_id == owner, NutritionMeal.deleted.is_(False),
                   NutritionMeal.diary_date.between(first, today), NutritionDay.status == 'complete'))
    totals: dict[date, Decimal] = defaultdict(Decimal)
    incomplete = set()
    for day, snapshot in rows:
        actual = snapshot.get('actual')
        kcal = known_decimal(actual.get('kcal') if isinstance(actual, dict) else None)
        if kcal is None or kcal < 0:
            incomplete.add(day)
        else:
            totals[day] += kcal
    return {day: total for day, total in totals.items() if day not in incomplete}


async def _weight_evidence(db: AsyncSession, owner: int, start: date, today: date, zone: ZoneInfo
                           ) -> tuple[dict[date, Decimal], list[dict]]:
    from api.nutrition.guided import weight_observations

    rows = await weight_observations(db, owner, since=datetime.combine(start, time.min, tzinfo=zone))
    weights = {}
    evidence = []
    for row in rows:
        if row['time_quality'] == 'server_received':
            continue
        encoded = row['measured_at']
        measured = datetime.fromisoformat(encoded) if isinstance(encoded, str) else encoded
        day = date.fromisoformat(row['diary_date']) if row['time_quality'] == 'date_only' else measured.astimezone(zone).date()
        value = known_decimal(row['weight_kg'])
        if not start <= day < today or day in weights or value is None or value <= 0:
            continue
        weights[day] = value
        evidence.append({'date': day.isoformat(), 'id': str(row['id']), 'value': str(value),
                         'measured_at': measured.isoformat()})
    return weights, evidence


def _decided(decision: NutritionAdjustmentDecision) -> dict:
    status = 'accepted' if decision.accepted else 'declined'
    return {'status': status, 'reason': f'adjustment_{status}', 'proposal': None}


@dataclass
class Evaluation:
    today: date
    week: date
    goal: NutritionGoalRevision | None
    latest_revision: int
    wire: dict
    evidence: dict[str, dict]


def _wire(assessment: Assessment, evidence: dict) -> dict:
    if assessment.proposal is None:
        return {'status': 'unavailable', 'reason': assessment.reason, 'proposal': None}
    payload = {'proposal': assessment.proposal, 'evidence': evidence}
    digest = sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return {'status': 'available', 'reason': assessment.reason, 'proposal': {'id': digest, **assessment.proposal}}


async def evaluate(db: AsyncSession, account: Account, now: datetime) -> Evaluation:
    state = account.require_ready()
    owner = state.app_user_id
    goals = list(await db.scalars(select(NutritionGoalRevision).where(
        NutritionGoalRevision.app_user_id == owner).order_by(
            NutritionGoalRevision.effective_date.desc(), NutritionGoalRevision.revision.desc())))
    latest = max((goal.revision for goal in goals), default=0)
    fallback_zone = next((zone for row in goals if (zone := _program_zone(row)) is not None), ZoneInfo('UTC'))
    active = next((goal for goal in goals if goal.effective_date <= now.astimezone(
        _program_zone(goal) or fallback_zone).date()), None)
    zone = (_program_zone(active) if active is not None else None) or fallback_zone
    today = now.astimezone(zone).date()
    week = today - today.weekday() * DAY
    adaptive_start = today - (OBSERVATION_DAYS - 1) * DAY
    historical_start = today - HISTORICAL_ALLOCATION_DAYS * DAY
    first_scope = min(adaptive_start, historical_start - 6 * DAY)
    decision_rows = list(await db.scalars(select(NutritionAdjustmentDecision).where(
        NutritionAdjustmentDecision.app_user_id == owner, NutritionAdjustmentDecision.epoch == state.epoch,
        NutritionAdjustmentDecision.scope_date.between(first_scope, today),
    ).order_by(NutritionAdjustmentDecision.decided_at.desc(), NutritionAdjustmentDecision.proposal_id)))
    weekly = next((row for row in decision_rows if row.kind == 'weekly' and row.scope_date == week), None)
    adaptive = next((row for row in decision_rows if row.kind == 'adaptive' and row.scope_date >= adaptive_start
                     and active is not None and row.goal_revision == active.revision), None)
    allocations = []
    historical = {}
    for decision in decision_rows:
        for day, row in applicable_weekly_targets(decision, goals):
            if decision is weekly:
                allocations.append(row)
            elif decision.scope_date < week and historical_start <= day < today:
                historical.setdefault(day, row)

    reason = 'goal_required' if active is None else 'guided_required'
    evaluations = dict.fromkeys(KINDS, Assessment(reason))
    plan = _plan(active) if active is not None else None
    evidence = {}
    if plan is not None:
        first = today - OBSERVATION_DAYS * DAY
        diary = await _known_diary(db, owner, first, today)
        future = [goal for goal in goals if goal.effective_date > today]
        weights, dated = {}, []
        if adaptive is None:
            if future:
                evaluations['adaptive'] = Assessment('future_goal_pending')
            else:
                if today - plan.effective_date >= OBSERVATION_DAYS * DAY:
                    weights, dated = await _weight_evidence(db, owner, first, today, zone)
                evaluations['adaptive'] = adaptive_proposal(today, plan, diary, weights, allocation_active=any(
                    row['date'] > today.isoformat() for row in allocations))
        if weekly is None:
            evaluations['weekly'] = (Assessment('future_goal_pending') if any(
                goal.effective_date < week + 7 * DAY for goal in future) else weekly_proposal(today, plan, diary))
        common = {'rules_version': VERSION, 'epoch': str(state.epoch), 'seq': state.committed_seq,
                  'today': today.isoformat(), 'zone': zone.key, 'goal_id': str(active.id), 'program': active.program}
        evidence['adaptive'] = {**common, 'kind': 'adaptive', 'weights': dated,
                                'diary': {day.isoformat(): amount(diary[day]) for day in sorted(diary) if day < today}}
        start = max(week, plan.effective_date)
        evidence['weekly'] = {**common, 'kind': 'weekly',
                              'diary': {day.isoformat(): amount(diary[day]) for day in sorted(diary) if day >= start}}

    return Evaluation(today, week, active, latest, {
        'adaptive': _decided(adaptive) if adaptive is not None else _wire(evaluations['adaptive'], evidence.get('adaptive', {})),
        'weekly': _decided(weekly) if weekly is not None else _wire(evaluations['weekly'], evidence.get('weekly', {})),
        'allocations': allocations,
        'historical_allocations': [historical[day] for day in sorted(historical)],
    }, evidence)


async def decide(db: AsyncSession, account: Account, kind: str, proposal_id: str, accept: bool,
                 now: datetime) -> Evaluation:
    state = account.require_ready()
    prior = await db.get(NutritionAdjustmentDecision, (state.app_user_id, state.epoch, proposal_id))
    if prior is not None:
        if prior.kind != kind or prior.accepted != accept:
            fail(409, 'adjustment_already_decided')
        return await evaluate(db, account, now)

    evaluated = await evaluate(db, account, now)
    proposal = evaluated.wire[kind]['proposal']
    if proposal is None or proposal['id'] != proposal_id:
        fail(409, 'adjustment_stale')
    decision = NutritionAdjustmentDecision(
        app_user_id=state.app_user_id, epoch=state.epoch, proposal_id=proposal_id, kind=kind,
        scope_date=evaluated.today if kind == 'adaptive' else evaluated.week, goal_revision=evaluated.goal.revision,
        accepted=accept, decided_at=now, proposal=proposal, evidence=evaluated.evidence[kind],
    )
    db.add(decision)
    history = adjustment_document(decision)
    if kind == 'adaptive' and accept:
        from api.nutrition.settings import save_goal

        await save_goal(db, account, expected_revision=evaluated.latest_revision,
                        effective_date=date.fromisoformat(proposal['effective_date']),
                        targets={key: Decimal(value) for key, value in proposal['target'].items()},
                        source='adapted', program=evaluated.goal.program, extra_documents=[history])
    else:
        append_documents(db, state, [history])
    await db.flush()
    return await evaluate(db, account, now)
