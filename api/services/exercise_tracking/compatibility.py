import json
from typing import Mapping
from uuid import UUID
from api.schemas.exercise_tracking import TrackingLoad, TrackingSetSnapshot, LoadOrder


def recommendation_key(snapshot: TrackingSetSnapshot) -> str:
    p = snapshot.profile
    return json.dumps([snapshot.schema_version,p.metric,p.load_family,p.weight_basis,p.implement_count,snapshot.equipment_context.physical_key], ensure_ascii=False, separators=(',', ':'))


def compare_tracking_load(left: TrackingLoad, right: TrackingLoad, orders: Mapping[tuple[UUID,int],tuple[UUID,...]]) -> LoadOrder:
    def order(a,b): return 'equal' if a == b else 'harder' if a > b else 'easier'
    if left.mode == right.mode:
        if left.mode in ('external_weight','added_weight'): return order(left.weight_kg,right.weight_kg)
        if left.mode == 'assistance_kg': return order(-left.assistance_kg,-right.assistance_kg)
        if left.mode == 'bodyweight': return 'equal'
        a,b = left.band,right.band
        if a.set_id != b.set_id: return 'incomparable'
        if a.band_id == b.band_id: return 'equal'
        if a.order_revision != b.order_revision: return 'incomparable'
        ids = orders.get((a.set_id,a.order_revision))
        if not ids or len(set(ids)) != len(ids) or a.band_id not in ids or b.band_id not in ids: return 'incomparable'
        if ids.index(a.band_id) != a.position or ids.index(b.band_id) != b.position: return 'incomparable'
        sign = -1 if left.mode == 'band_assistance' else 1
        return order(sign*a.position,sign*b.position)
    body = {'assistance_kg','band_assistance','bodyweight','added_weight'}
    if left.mode not in body or right.mode not in body: return 'incomparable'
    if {left.mode,right.mode} == {'assistance_kg','band_assistance'}: return 'incomparable'
    def rank(load):
        if load.mode == 'assistance_kg': return -load.assistance_kg
        if load.mode == 'band_assistance': return -1
        return load.weight_kg if load.mode == 'added_weight' else 0
    return order(rank(left),rank(right))
