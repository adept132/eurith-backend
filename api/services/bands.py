"""Owner scoped band identities and append-only historical orders."""
from datetime import UTC, datetime
from collections.abc import Sequence, Mapping
from uuid import UUID
from fastapi import HTTPException
from sqlalchemy import select
from api.schemas.bands import BandSetView, BandView
from api.services.models import BandSet, Band, BandSetOrderVersion, BandAvailabilityDefault, GymProfile


def resolve_available_bands(sets: Sequence[BandSetView], gym_id: UUID | None,
                            defaults: Mapping[UUID, bool], overrides: Mapping[UUID, bool]) -> tuple[BandSetView, ...]:
    return tuple(s for s in sets if s.deleted_at is None
                 and (s.ownership == 'personal' or s.gym_id == gym_id)
                 and overrides.get(s.id, defaults.get(s.id, s.ownership == 'gym')))


async def owned_gym(db, owner_id, gym_id):
    gym = await db.get(GymProfile, gym_id)
    if gym is None or gym.app_user_id != owner_id or gym.deleted_at is not None:
        raise HTTPException(404, 'Gym not found')
    return gym


async def owned_set(db, owner_id, set_id, *, archived=False, lock=False):
    query = select(BandSet).where(BandSet.id == set_id, BandSet.app_user_id == owner_id)
    if lock:
        query = query.with_for_update()
    row = await db.scalar(query)
    if row is None or (row.deleted_at is not None and not archived):
        raise HTTPException(404, 'Band set not found')
    return row


async def view(db, row):
    bands = (await db.scalars(select(Band).where(Band.set_id == row.id, Band.deleted_at.is_(None)).order_by(Band.position))).all()
    return BandSetView(id=row.id, name=row.name, ownership=row.ownership, gym_id=row.gym_id, revision=row.revision,
                       order_revision=row.order_revision, deleted_at=row.deleted_at,
                       bands=[BandView.model_validate(b) for b in bands])


async def conflict(db, row):
    current = await view(db, row)
    raise HTTPException(409, {'error': 'band_revision_conflict', 'revision': row.revision,
                              'current': current.model_dump(mode='json')})


async def list_band_sets(db, owner_id):
    rows = (await db.scalars(select(BandSet).where(BandSet.app_user_id == owner_id).order_by(BandSet.id))).all()
    return [await view(db, row) for row in rows]


async def put_band_set(db, owner_id, payload, expected_revision):
    # Serialize library writes per owner, including concurrent first creation.
    from api.services.models import AppUser
    await db.scalar(select(AppUser).where(AppUser.id == owner_id).with_for_update())
    current = await db.scalar(select(BandSet).where(BandSet.id == payload.id).with_for_update())
    if current and (current.app_user_id != owner_id or current.deleted_at is not None):
        raise HTTPException(404, 'Band set not found')
    if payload.gym_id is not None:
        await owned_gym(db, owner_id, payload.gym_id)
    incoming = sorted(payload.bands, key=lambda b: b.position)
    ids = [str(b.id) for b in incoming]
    existing = (await db.scalars(select(Band).where(Band.set_id == payload.id))).all() if current else []
    by_id = {b.id: b for b in existing}
    for b in incoming:
        member = await db.get(Band, b.id)
        if member and (member.set_id != payload.id or member.deleted_at is not None):
            raise HTTPException(404, 'Band not found')
    if current:
        before = await view(db, current)
        if (current.name == payload.name and current.ownership == payload.ownership and current.gym_id == payload.gym_id
                and before.bands == incoming):
            await db.commit()
            return before
        if current.revision != expected_revision:
            await conflict(db, current)
        if current.ownership != payload.ownership or current.gym_id != payload.gym_id:
            raise HTTPException(422, 'Physical set ownership and home gym are immutable')
        old_ids = [str(b.id) for b in sorted(existing, key=lambda b: b.position) if b.deleted_at is None]
        current.name = payload.name
        current.revision += 1
        if ids != old_ids:
            current.order_revision += 1
    else:
        if expected_revision != 0:
            raise HTTPException(404, 'Band set not found')
        current = BandSet(id=payload.id, name=payload.name, app_user_id=owner_id, ownership=payload.ownership,
                          gym_id=payload.gym_id, revision=1, order_revision=1)
        db.add(current)
        await db.flush()
        old_ids = None
    now = datetime.now(UTC)
    for member in existing:
        if str(member.id) not in ids and member.deleted_at is None:
            member.deleted_at = now
    for b in incoming:
        values = b.model_dump(exclude={'id', 'deleted_at'})
        if b.id in by_id:
            for key, value in values.items(): setattr(by_id[b.id], key, value)
        else:
            db.add(Band(id=b.id, set_id=payload.id, **values))
    if ids != old_ids:
        db.add(BandSetOrderVersion(set_id=current.id, order_revision=current.order_revision, band_ids=ids))
    await db.flush()
    result = await view(db, current)
    await db.commit()
    return result


async def delete_band_set(db, owner_id, set_id, expected_revision):
    row = await owned_set(db, owner_id, set_id, archived=True, lock=True)
    if row.deleted_at is None:
        if row.revision != expected_revision:
            await conflict(db, row)
        row.deleted_at = datetime.now(UTC)
        row.revision += 1
    result = await view(db, row)
    await db.commit()
    return result


async def availability(db, owner_id, gym_id, set_id, payload=None):
    from api.schemas.bands import BandAvailability
    await owned_gym(db, owner_id, gym_id)
    row = await owned_set(db, owner_id, set_id, lock=payload is not None)
    if row.ownership != 'personal' and row.gym_id != gym_id:
        raise HTTPException(404, 'Band set not found')
    saved = await db.get(BandAvailabilityDefault, (owner_id, gym_id, set_id))
    if payload:
        revision = saved.revision if saved else 0
        if saved and saved.default_bring == payload.default_bring:
            pass
        elif revision != payload.expected_revision:
            raise HTTPException(409, {'error': 'band_revision_conflict', 'revision': revision})
        elif saved:
            saved.default_bring = payload.default_bring
            saved.revision += 1
        else:
            saved = BandAvailabilityDefault(app_user_id=owner_id, gym_id=gym_id, set_id=set_id,
                                           default_bring=payload.default_bring, revision=1)
            db.add(saved)
        await db.commit()
    return BandAvailability(default_bring=saved.default_bring if saved else row.ownership == 'gym',
                            revision=saved.revision if saved else 0)


async def validate_band_snapshot(db, owner_id, snapshot):
    # Archives and changed labels never invalidate saved physical identities.
    band_set = await owned_set(db, owner_id, snapshot.set_id, archived=True)
    member = await db.get(Band, snapshot.band_id)
    order = await db.get(BandSetOrderVersion, (snapshot.set_id, snapshot.order_revision))
    if member is None or member.set_id != snapshot.set_id:
        raise HTTPException(404, 'Band not found')
    if (order is None or snapshot.position >= len(order.band_ids)
            or order.band_ids[snapshot.position] != str(snapshot.band_id)):
        raise HTTPException(409, {'error': 'band_order_conflict', 'revision': band_set.revision,
                                  'order_revision': band_set.order_revision})


async def validate_overrides(db, owner_id, overrides):
    for set_id in overrides:
        await owned_set(db, owner_id, UUID(str(set_id)), archived=True)


async def reorder_band_set(db, owner_id, set_id, payload):
    from api.schemas.bands import BandSetPayload
    # Keep the owner lock through the shared PUT to prevent lost concurrent additions.
    from api.services.models import AppUser
    await db.scalar(select(AppUser).where(AppUser.id == owner_id).with_for_update())
    row = await owned_set(db, owner_id, set_id, lock=True)
    current = await view(db, row)
    by_id = {b.id: b for b in current.bands}
    if any(b not in by_id for b in payload.band_ids):
        raise HTTPException(404, 'Band not found')
    if set(payload.band_ids) != set(by_id):
        raise HTTPException(422, 'Reorder requires every active band exactly once')
    members = [by_id[b].model_copy(update={'position': i}) for i, b in enumerate(payload.band_ids)]
    return await put_band_set(db, owner_id, BandSetPayload(id=set_id, name=row.name, ownership=row.ownership,
        gym_id=row.gym_id, bands=members, expected_revision=payload.expected_revision), payload.expected_revision)
