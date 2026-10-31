"""Reproducible arithmetic and model sensitivity validation, without advice."""
import argparse
import json
import sys
from dataclasses import replace
from datetime import datetime,timezone
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from api.schemas.exercise_tracking import TrackingSetSnapshot
from api.schemas.analytics_context import BodyMassSnapshot
from api.services.fatigue.tracking import tracking_impulse
from api.services.fatigue.regional import regional_impulse,RegionalReference
from api.services.fatigue.params import DEFAULT_REGIONAL_PARAMS,DEFAULT_PARAMS
from api.services.progression.params import EFFORT_TO_RIR
from api.services.fatigue.core import SetImpulse,split_to_compartments


def compare(fixtures,output):
    data=json.loads(Path(fixtures).read_text(encoding='utf-8'))
    lines=['# P1-11 fatigue shadow validation','','Model: p1-11-fatigue-v1. A/B/C remain independent. No user recommendation.','',
        'A decay priors: systemic 36h, muscular 48h; C decay prior: 84h. No personal calibration.','',
        '| Fixture | New A (AU total) | Legacy A if projected kg/reps | B status |', '|---|---:|---:|---|']
    differences=[]
    for case in data['fatigue']:
        s=TrackingSetSnapshot.model_validate(case['snapshot'])
        i=tracking_impulse(s,None,case['tier'],{'chest':1.,'triceps':.5,'front_delts':.5})
        total=None if i.systemic_au is None else i.systemic_au+sum(i.muscle_au.values())
        for key,got in [('total_au',total),('systemic_au',i.systemic_au),('mechanical_value',i.mechanical.value)]:
            if key in case and (got is None or abs(got-case[key])>1e-6):differences.append(case['name']+':'+key)
        if 'muscle_au' in case:
            for muscle,value in case['muscle_au'].items():
                if abs(i.muscle_au.get(muscle,0)-value)>1e-6:differences.append(case['name']+':'+muscle)
        load=s.result.load;dose=s.result.actual_reps
        legacy='unsupported'
        if load and load.mode=='external_weight' and load.weight_kg and dose:
            old=split_to_compartments(SetImpulse(datetime.now(timezone.utc),load.weight_kg,dose,EFFORT_TO_RIR[s.result.effort_level],'chest',('triceps','front_delts'),case['tier']),DEFAULT_PARAMS)
            legacy=f'{old.systemic+sum(old.muscular.values()):.6f}'
        lines.append(f"| {case['name']} | {total if total is not None else 'unknown'} | {legacy} | {i.mechanical.status} |")
    lines+=['','| Regional fixture | rho=.25 | rho=.5 | rho=.75 |','|---|---:|---:|---:|']
    for case in data['regional']:
        s=TrackingSetSnapshot.model_validate(case['snapshot'])
        mass=BodyMassSnapshot.model_validate(case['body_mass']) if case.get('body_mass') else None
        at=datetime(2026,10,31,tzinfo=timezone.utc)
        ref=RegionalReference(case['reference_kg'],'validation',at,None,'p1-11-fatigue-v1',s.equipment_context.physical_key) if case.get('reference_kg') else None
        values=[]
        for rho in [.25,.5,.75]:
            obs=regional_impulse(s,None,ref,mass,replace(DEFAULT_REGIONAL_PARAMS,rho=rho),observed_at=at,load_context=case.get('load_context'))
            value=next(x.value_cu for x in obs if x.region in s.profile.regional_profile.regions and s.profile.regional_profile.regions[x.region])
            values.append(value)
        if abs(values[1]-case['value_cu'])>1e-6:differences.append(case['name']+':C')
        lines.append(f"| {case['name']} | {values[0]:.6f} | {values[1]:.6f} | {values[2]:.6f} |")
    lines+=['',f'Arithmetic discrepancies: {len(differences)}.',
        '','Legacy/new differences: seconds/steps and elastic loads retain AU with explicit unsupported B; unknown quantity remains unknown; empty sled has positive saved-model reference, never invented tare.',
        '','Sensitivity: magnitudes vary with rho, especially empty sled. These are model assumptions, not physiological confidence intervals. No C-based recovery or deload conclusion is produced.',
        '','Release gate: default remains legacy. Shadow keeps supported legacy decisions, suppresses false recovery certainty for unmeasurable new work. Active A requires same owner/model/context/coverage and sufficient channel history; old chronic values are never AU baselines. Unknown data does not prohibit the whole workout.']
    Path(output).parent.mkdir(parents=True,exist_ok=True)
    Path(output).write_text('\n'.join(lines)+'\n',encoding='utf-8')
    if differences: raise SystemExit('Arithmetic discrepancies: '+', '.join(differences))
    print('Arithmetic discrepancies: 0; validation report written')

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--fixtures',required=True);parser.add_argument('--output',required=True)
    args=parser.parse_args();compare(args.fixtures,args.output)
