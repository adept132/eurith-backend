"""Shared offline replay goldens, recomputed through the deployed Python core."""
import json
from pathlib import Path
from datetime import datetime
import pytest
from api.services.fatigue import core
from api.services.fatigue.params import FatigueParams
from api.services.fatigue.service import _replacement_tracking_events,summarize_tracking_events,_daily_series

CASES=json.loads((Path(__file__).parent/'fixtures/p116_fatigue_replay.json').read_text(encoding='utf-8'))
@pytest.mark.parametrize('case',CASES,ids=lambda c:c['name'])
def test_offline_fatigue_shared_golden(case):
    e=case['evidence'];now=datetime.fromisoformat(case['now'])
    raw=e['params'];raw={**raw,'a_split_by_tier':{int(k):v for k,v in raw['a_split_by_tier'].items()}}
    p=FatigueParams(**raw);events={};expected=[]
    if e['mode']=='active':
        loaded=_replacement_tracking_events(1,e['tracking_historical_events']+case['tracking'],now=now,legacy_count=e['legacy_historical_count'])
        summary=summarize_tracking_events(loaded,now=now)
        for m,value in summary.muscles.items():
            if value is None or loaded.legacy_count:continue
            own=[(x.at,x.impulse.muscle_au[m]) for x in loaded.events if m in x.impulse.muscle_au]
            days=min(p.window_days,(now.date()-min(at.date() for at,_ in own)).days+1)
            if core.readiness_z(_daily_series(own,p.tau_muscular_h,now,days),p).band=='fatigued':expected.append(m)
    else:
        impulses=[core.SetImpulse(**{**r,'at':datetime.fromisoformat(r['at'])}) for r in e['historical_events']+case['active']]
        days=min(p.window_days,(now.date()-min(x.at.date() for x in impulses)).days+1)
        for i in impulses:
            for m,v in core.split_to_compartments(i,p).muscular.items():events.setdefault(m,[]).append((i.at,v))
        expected=[m for m,own in events.items() if core.readiness_z(_daily_series(own,p.tau_muscular_h,now,days),p).band=='fatigued']
    assert sorted(expected)==case['expected']
