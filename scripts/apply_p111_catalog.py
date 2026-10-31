"""Apply reviewed catalog explicitly to a dedicated local P1-11 test database."""
import argparse
import asyncio
import os
import sys
from pathlib import Path
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


async def run(dry_run: bool):
    raw = os.environ.get('TEST_DATABASE_URL')
    if not raw:
        raise SystemExit('Dedicated local TEST_DATABASE_URL is required')
    url = make_url(raw)
    if url.host not in {'localhost', '127.0.0.1', '::1'} or not (url.database or '').startswith('eurith_p111_test'):
        raise SystemExit('Only a dedicated local P1-11 test database is permitted')
    os.environ['DATABASE_URL'] = raw
    from api.services.exercise_catalog_tracking import apply_tracking_catalog, load_tracking_catalog
    engine = create_async_engine(url)
    try:
        async with AsyncSession(engine) as db:
            async with db.begin():
                report = await apply_tracking_catalog(db, load_tracking_catalog(), dry_run=dry_run)
                print(report.model_dump_json(indent=2))
        return 1 if report.issues else 0
    finally:
        await engine.dispose()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    raise SystemExit(asyncio.run(run(args.dry_run)))
