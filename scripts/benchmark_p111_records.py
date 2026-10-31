"""Reproducible native-history CPU measurement, independent of SQL budgets."""
import json
import sys
from pathlib import Path
from time import perf_counter
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from tests.test_tracking_records import point, NOW
from api.services.analytics.tracking_records import tracking_record_history

for size in (100, 500, 1000, 5000):
    # Independent Pareto axes retain all points, exposing worst-case O(n²).
    points=[point(value=size+1-i,weight=1+i,id=1+i,days=1) for i in range(size)]
    started=perf_counter()
    result=tracking_record_history(points,as_of=NOW)
    print(json.dumps(dict(points=size,seconds=round(perf_counter()-started,6),frontier=len(result['frontier']),events=len(result['events']))),flush=True)
