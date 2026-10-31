"""Candidate grouping and physical comparability are separate checks."""
import json
from typing import Mapping
from uuid import UUID

from api.schemas.exercise_tracking import TrackingLoad, TrackingSetSnapshot, LoadOrder

BandOrders = Mapping[tuple[UUID, int], tuple[UUID, ...]]


def recommendation_key(snapshot: TrackingSetSnapshot) -> str:
    """Coarse candidate grouping only; always apply recommendation_compatible too."""
    profile = snapshot.profile
    components = [
        snapshot.schema_version,
        profile.metric,
        profile.load_family,
        profile.weight_basis,
        profile.implement_count,
        snapshot.equipment_context.physical_key,
    ]
    return json.dumps(components, ensure_ascii=False, separators=(',', ':'))


def recommendation_compatible(
    left: TrackingSetSnapshot,
    right: TrackingSetSnapshot,
    orders: BandOrders,
) -> bool:
    """Require comparable physical contexts, including every saved target/result.

    A target from one band set cannot conceal a performed load from another.
    Missing loads supply no recommendation basis. Gym labels are irrelevant.
    """
    if recommendation_key(left) != recommendation_key(right):
        return False

    def loads(snapshot: TrackingSetSnapshot) -> tuple[TrackingLoad, ...]:
        candidates = (
            snapshot.target.load if snapshot.target is not None else None,
            snapshot.result.load,
        )
        return tuple(load for load in candidates if load is not None)

    left_loads, right_loads = loads(left), loads(right)
    if not left_loads or not right_loads:
        return False
    contexts = left_loads + right_loads
    return all(
        compare_tracking_load(first, second, orders) != 'incomparable'
        for index, first in enumerate(contexts)
        for second in contexts[index + 1:]
    )


def _order(left: float, right: float) -> LoadOrder:
    if left == right:
        return 'equal'
    return 'harder' if left > right else 'easier'


def compare_tracking_load(
    left: TrackingLoad, right: TrackingLoad, orders: BandOrders,
) -> LoadOrder:
    if left.mode == right.mode:
        if left.mode in ('external_weight', 'added_weight'):
            return _order(left.weight_kg, right.weight_kg)
        if left.mode == 'assistance_kg':
            return _order(-left.assistance_kg, -right.assistance_kg)
        if left.mode == 'bodyweight':
            return 'equal'

        left_band, right_band = left.band, right.band
        if left_band.set_id != right_band.set_id:
            return 'incomparable'
        if left_band.band_id == right_band.band_id:
            return 'equal'
        if left_band.order_revision != right_band.order_revision:
            return 'incomparable'
        identities = orders.get((left_band.set_id, left_band.order_revision))
        if not identities or len(set(identities)) != len(identities):
            return 'incomparable'
        if left_band.band_id not in identities or right_band.band_id not in identities:
            return 'incomparable'
        if (identities.index(left_band.band_id) != left_band.position
                or identities.index(right_band.band_id) != right_band.position):
            return 'incomparable'
        sign = -1 if left.mode == 'band_assistance' else 1
        return _order(sign * left_band.position, sign * right_band.position)

    bodyweight_modes = {'assistance_kg', 'band_assistance', 'bodyweight', 'added_weight'}
    if left.mode not in bodyweight_modes or right.mode not in bodyweight_modes:
        return 'incomparable'
    if {left.mode, right.mode} == {'assistance_kg', 'band_assistance'}:
        return 'incomparable'

    def bodyweight_rank(load: TrackingLoad) -> float:
        if load.mode == 'assistance_kg':
            return -load.assistance_kg
        if load.mode == 'band_assistance':
            return -1
        if load.mode == 'added_weight':
            return load.weight_kg
        return 0

    return _order(bodyweight_rank(left), bodyweight_rank(right))
