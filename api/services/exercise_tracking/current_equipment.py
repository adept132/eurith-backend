"""Assemble confirmed current equipment without manufacturing a first assignment."""
from copy import deepcopy
from api.schemas.tracking_configuration import validate_template
from api.services.gym_selection import _get, requirement_groups
from api.services.exercise_tracking.equipment import available_loads


def assemble_tracking_defaults(exercise, gym=None, bands=(), previous=None, setup=None, *, added_loads=()):
    profile = exercise.tracking_profile
    result = deepcopy(previous or {})
    metric = profile['metric']
    result.setdefault('range', {'minimum':20,'maximum':40,'increment':5} if metric == 'steps' else
        {'minimum':20,'maximum':None if profile['allowed_modes'] == ['bodyweight'] else 60,'increment':5} if metric == 'seconds' else
        {'minimum':6,'maximum':12,'increment':1})
    setup_plates = _get(setup,'plate_inventory')
    plates = deepcopy(_get(gym,'discs',[]) or []) if setup_plates is None else [{**item, 'unit':_get(setup,'step_unit','kg')} for item in setup_plates]
    inventory = {'added_loads':deepcopy(list(added_loads or ())), 'implements':deepcopy(_get(gym,'implements',[]) or []),
                 'plates':plates,
                 'loading_sides':_get(setup,'loading_sides',1)}
    setup_id = _get(setup,'id')
    old = result.get('equipment', {})
    if old.get('inventory', {}).get('plate_loading') == 'single':
        inventory['plate_loading'] = 'single'
    # A calibrated own-machine scale is explicit, never global configured steps.
    if setup_id and str(old.get('context',{}).get('setup_id')) == str(setup_id):
        for key in ('load_values','step_unit'):
            if key in old.get('inventory',{}):
                inventory[key] = deepcopy(old['inventory'][key])
    if setup is not None and hasattr(setup,'load_values'):
        inventory['load_values'] = list(setup.load_values or [])
        inventory['step_unit'] = setup.step_unit
    modes = profile['allowed_modes']
    loads = [load.model_dump(mode='json') for load in available_loads(profile, inventory)]
    if 'bodyweight' in modes:
        loads.append({'mode':'bodyweight'})
    for band_set in bands:
        for band in band_set.bands:
            if band.deleted_at is not None:
                continue
            for mode in modes:
                if mode in ('band_assistance','band_resistance'):
                    loads.append({'mode':mode,'band':{'set_id':str(band_set.id),'band_id':str(band.id),
                        'order_revision':band_set.order_revision,'position':band.position,'label':band.label,
                        'nominal_min_kg':band.nominal_min_kg,'nominal_max_kg':band.nominal_max_kg}})
    codes = sorted({str(_get(item,'code')) for group in requirement_groups(profile) for item in group})
    physical = f'setup:{setup_id}' if setup_id else 'portable:' + ','.join(codes) + ':' + profile['weight_basis'] + ':' + str(profile.get('implement_count') or 1)
    result['equipment'] = {'context':{'gym_profile_id':str(gym.id) if gym is not None and gym.id else None,
        'setup_id':str(setup_id) if setup_id else None,'load_mode':_get(setup,'load_mode'), 'physical_key':physical},
        'loads':loads,'inventory':inventory}
    result.setdefault('retained_targets',{})
    return validate_template(result)


async def assemble_current_tracking_defaults(db, exercise, gym=None, bands=(), previous=None, setup=None):
    """Re-resolve current owner/place/exercise/physical-context preference."""
    from sqlalchemy import select
    from api.services.models import ExerciseEquipmentPreference
    initial = assemble_tracking_defaults(exercise, gym, bands, previous, setup)
    if gym is None or not gym.id or not getattr(gym, 'app_user_id', None):
        return initial
    context_key = 'p111-added:' + initial['equipment']['context']['physical_key']
    preference = await db.scalar(select(ExerciseEquipmentPreference).where(
        ExerciseEquipmentPreference.app_user_id == gym.app_user_id,
        ExerciseEquipmentPreference.gym_id == gym.id,
        ExerciseEquipmentPreference.exercise_source == ('user' if exercise.app_user_id is not None else 'global'),
        ExerciseEquipmentPreference.exercise_id == exercise.id,
        ExerciseEquipmentPreference.context_key == context_key))
    return assemble_tracking_defaults(exercise, gym, bands, previous, setup,
        added_loads=preference.added_loads if preference else ())
