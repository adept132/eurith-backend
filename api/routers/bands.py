"""Authenticated reusable band library."""
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException
from api.deps import get_db
from api.services.app_user_service import get_current_app_user
from api.schemas.bands import BandSetPayload, BandSetView, BandAvailability, AvailabilityPayload, BandDeletePayload, BandOrderPayload
from api.services.bands import list_band_sets, owned_set, view, put_band_set, delete_band_set, availability, reorder_band_set
router = APIRouter(prefix='/bands', tags=['bands'])


@router.get('/sets', response_model=list[BandSetView])
async def list_sets(db=Depends(get_db), user=Depends(get_current_app_user)):
    return await list_band_sets(db, user.id)


@router.get('/sets/{set_id}', response_model=BandSetView)
async def get_set(set_id: UUID, db=Depends(get_db), user=Depends(get_current_app_user)):
    return await view(db, await owned_set(db, user.id, set_id, archived=True))


@router.put('/sets', response_model=BandSetView)
async def put_set(payload: BandSetPayload, db=Depends(get_db), user=Depends(get_current_app_user)):
    return await put_band_set(db, user.id, payload, payload.expected_revision)


@router.put('/sets/{set_id}', response_model=BandSetView)
async def put_set_by_id(set_id: UUID, payload: BandSetPayload, db=Depends(get_db), user=Depends(get_current_app_user)):
    if set_id != payload.id:
        raise HTTPException(422, 'Band set ID mismatch')
    return await put_band_set(db, user.id, payload, payload.expected_revision)


@router.delete('/sets/{set_id}', response_model=BandSetView)
async def delete_set(set_id: UUID, payload: BandDeletePayload, db=Depends(get_db), user=Depends(get_current_app_user)):
    return await delete_band_set(db, user.id, set_id, payload.expected_revision)


@router.get('/availability/{gym_id}/{set_id}', response_model=BandAvailability)
async def get_availability(gym_id: UUID, set_id: UUID, db=Depends(get_db), user=Depends(get_current_app_user)):
    return await availability(db, user.id, gym_id, set_id)


@router.put('/availability/{gym_id}/{set_id}', response_model=BandAvailability)
async def put_availability(gym_id: UUID, set_id: UUID, payload: AvailabilityPayload, db=Depends(get_db), user=Depends(get_current_app_user)):
    return await availability(db, user.id, gym_id, set_id, payload)


@router.put('/sets/{set_id}/order', response_model=BandSetView)
async def put_order(set_id: UUID, payload: BandOrderPayload, db=Depends(get_db), user=Depends(get_current_app_user)):
    return await reorder_band_set(db, user.id, set_id, payload)
