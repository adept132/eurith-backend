from base64 import urlsafe_b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from hmac import compare_digest, digest
import json
import os
from uuid import UUID

from sqlalchemy import delete, select, tuple_

from api.nutrition.adjustment_models import adjustment_documents
from api.nutrition.admission import Account, fail
from api.nutrition.ledger import day_document, document, encoded, food_payload, meal_document, saved_item_document
from api.nutrition.models import (
    NutritionDay, NutritionEvent, NutritionFood, NutritionMeal, NutritionMealLine, NutritionSavedItem, NutritionSnapshot,
    NutritionSnapshotPage,
)
from api.nutrition.settings import current_goal, profile_document


PAGE_SIZE = 200
END_OF_SEQUENCE = 2**31 - 1


def secret():
    value = os.environ.get("NUTRITION_CURSOR_SECRET", "").encode()
    if len(value) < 32:
        fail(503, "nutrition_sync_not_configured")
    return value


def token(kind, state, **fields):
    payload = encoded({"kind": kind, "owner": state.app_user_id, "epoch": str(state.epoch), **fields})
    return urlsafe_b64encode(digest(secret(), payload, "sha256") + payload).decode().rstrip("=")


def decode(value, kind, state):
    try:
        raw = urlsafe_b64decode(value + "=" * (-len(value) % 4))
        signature, payload = raw[:32], raw[32:]
        if not compare_digest(signature, digest(secret(), payload, "sha256")):
            raise ValueError
        claims = json.loads(payload)
        if claims["kind"] != kind or claims["owner"] != state.app_user_id:
            raise ValueError
    except (Base64Error, ValueError, KeyError, TypeError):
        fail(400, "invalid_cursor")
    if claims["epoch"] != str(state.epoch):
        fail(409, "epoch_mismatch")
    return claims


async def pull(db, account: Account, cursor, limit):
    account.require_adult()
    claims = (decode(cursor, "pull", account.state) if cursor and account.state is not None
              else {"seq": 0, "idx": END_OF_SEQUENCE, "high": None})
    state = account.require_ready()
    seq, index = claims["seq"], claims["idx"]
    high = claims["high"] if claims["high"] is not None else state.committed_seq
    events = list(await db.scalars(select(NutritionEvent).where(
        NutritionEvent.app_user_id == state.app_user_id,
        tuple_(NutritionEvent.seq, NutritionEvent.item_index) > (seq, index),
        NutritionEvent.seq <= high,
    ).order_by(NutritionEvent.seq, NutritionEvent.item_index).limit(limit + 1)))
    more = len(events) > limit
    events = events[:limit]
    next_cursor = (token("pull", state, seq=events[-1].seq, idx=events[-1].item_index, high=high) if more
                   else token("pull", state, seq=high, idx=END_OF_SEQUENCE, high=None))
    return {"events": [
        {"seq": event.seq, "item_index": event.item_index,
         "transaction_event_count": event.transaction_event_count, **event.document} for event in events
    ], "next_cursor": next_cursor, "has_more": more, "high": high}


async def snapshot_documents(db, account):
    owner = account.state.app_user_id
    goal = await current_goal(db, owner) if account.profile.mode in ("manual", "guided") else None
    docs = [profile_document(account, goal)]
    foods = await db.scalars(select(NutritionFood).where(
        NutritionFood.app_user_id == owner).order_by(NutritionFood.id))
    docs.extend(document("food", food.id, food.revision, food_payload(food)) for food in foods)
    saved_items = (await db.scalars(select(NutritionSavedItem).where(
        NutritionSavedItem.app_user_id == owner).order_by(NutritionSavedItem.kind, NutritionSavedItem.id))).all()
    docs.extend(saved_item_document(item) for item in saved_items if item.kind != "occurrence")
    lines = await db.scalars(select(NutritionMealLine).where(
        NutritionMealLine.app_user_id == owner).order_by(NutritionMealLine.meal_id, NutritionMealLine.position))
    by_meal = defaultdict(list)
    for line in lines:
        by_meal[line.meal_id].append(line)
    meals = await db.scalars(select(NutritionMeal).where(
        NutritionMeal.app_user_id == owner).order_by(NutritionMeal.diary_date, NutritionMeal.id))
    docs.extend(meal_document(meal, by_meal[meal.id]) for meal in meals)
    days = await db.scalars(select(NutritionDay).where(
        NutritionDay.app_user_id == owner).order_by(NutritionDay.diary_date))
    docs.extend(day_document(day) for day in days)
    docs.extend(saved_item_document(item) for item in saved_items if item.kind == "occurrence")
    docs.extend(await adjustment_documents(db, account.state))
    return docs


def snapshot_summary(snapshot, state):
    return {
        "snapshot_id": snapshot.id, "snapshot_seq": snapshot.seq, "expires_at": snapshot.expires_at,
        "page_token": token("page", state, snapshot_id=str(snapshot.id), page=0),
    }


async def start_snapshot(db, account, bootstrap_id):
    state = account.state
    owner = state.app_user_id
    now = datetime.now(timezone.utc)
    await db.execute(delete(NutritionSnapshot).where(
        NutritionSnapshot.app_user_id == owner, NutritionSnapshot.expires_at <= now))
    # Multiple installations can read the same immutable snapshot and catch up with pull independently.
    snapshot = (await db.scalars(select(NutritionSnapshot).where(
        NutritionSnapshot.app_user_id == owner, NutritionSnapshot.epoch == state.epoch,
    ).order_by(NutritionSnapshot.seq.desc()).limit(1))).first()
    if snapshot is not None:
        return snapshot_summary(snapshot, state)
    docs = await snapshot_documents(db, account)
    chunks = [docs[i:i + PAGE_SIZE] for i in range(0, len(docs), PAGE_SIZE)]
    snapshot = NutritionSnapshot(app_user_id=owner, id=bootstrap_id, epoch=state.epoch,
                                 seq=state.committed_seq, expires_at=now + timedelta(hours=24),
                                 page_count=len(chunks))
    db.add(snapshot)
    await db.flush()
    db.add_all(NutritionSnapshotPage(app_user_id=owner, snapshot_id=snapshot.id, page=index, documents=chunk)
               for index, chunk in enumerate(chunks))
    return snapshot_summary(snapshot, state)


async def read_snapshot(db, account: Account, snapshot_id: UUID, page_token: str):
    account.require_adult()
    if account.state is None:
        fail(403, "setup_required")
    claims = decode(page_token, "page", account.state)
    state = account.require_ready()
    if claims["snapshot_id"] != str(snapshot_id):
        fail(400, "invalid_cursor")
    snapshot = await db.get(NutritionSnapshot, {"app_user_id": state.app_user_id, "id": snapshot_id})
    if (snapshot is None or snapshot.epoch != state.epoch
            or snapshot.expires_at <= datetime.now(timezone.utc)):
        fail(410, "snapshot_expired")
    page_number = claims["page"]
    page = await db.get(NutritionSnapshotPage, (state.app_user_id, snapshot.id, page_number))
    if page is None:
        fail(410, "snapshot_expired")
    complete = page_number + 1 == snapshot.page_count
    return {
        "documents": page.documents, "complete": complete,
        "next_page_token": None if complete else token("page", state, snapshot_id=str(snapshot.id),
                                                        page=page_number + 1),
        "resume_cursor": token("pull", state, seq=snapshot.seq, idx=END_OF_SEQUENCE, high=None) if complete else None,
    }
