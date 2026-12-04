from contextlib import asynccontextmanager
import asyncio
import os
from pathlib import Path

from fastapi import FastAPI, Depends, HTTPException
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import init_db
from api.deps import get_db
from api.nutrition.scan_media import scan_photo_cleanup_worker
from api.routers.splits import router as splits_router
from api.routers.exercises import router as exercises_router
from api.routers.exercise_aliases import router as exercise_aliases_router
from api.routers.auth import router as auth_router
from api.routers.workout_center import router as workout_center_router
from api.routers.workouts import router as workouts_router
from api.routers.workout_history import router as workout_history_router
from api.routers.workout_routines import router as workout_routines_router
from api.routers.workout_import import router as workout_import_router
from api.routers.plan_replacement import router as plan_replacement_router
from api.routers.progress import router as progress_router
from api.routers.analytics import router as analytics_router
from api.routers.profile import router as profile_router
from api.routers.social import router as social_router
from api.routers.social_links import router as social_links_router
from api.routers import social_friends, social_groups  # noqa: F401
from api.routers.workout_supersets import router as workout_supersets_router
from api.routers.mesocycles import router as mesocycles_router
from api.routers.microcycles import router as microcycles_router
from api.routers.plans import router as plans_router
from api.routers.calendar import router as calendar_router
from api.routers.data_io import router as data_io_router
from api.routers.milestones import router as milestones_router
from api.routers.goals import router as goals_router
from api.routers.body import router as body_router
from api.routers.sync import router as sync_router
from api.routers.account import router as account_router
from api.routers.nutrition import router as nutrition_router
from api.routers.nutrition_adjustments import router as nutrition_adjustments_router
from api.routers.nutrition_export import router as nutrition_export_router
from api.routers.nutrition_guided import router as nutrition_guided_router
from api.routers.nutrition_reset import router as nutrition_reset_router
from api.routers.nutrition_scanner import router as nutrition_scanner_router
from api.routers.nutrition_shared_catalog import router as nutrition_shared_catalog_router
from api.routers.nutrition_training_review import router as nutrition_training_review_router
from api.routers.readiness import router as readiness_router
from api.routers.periodization import router as periodization_router
from api.routers.notifications import router as notifications_router
from api.routers.reports import router as reports_router
from api.routers.gym_profiles import router as gym_profiles_router
from api.routers.releases import router as releases_router
from api.routers.internal_releases import router as internal_releases_router, webhook_router
from api.routers.warmups import router as warmups_router
from api.routers.bands import router as bands_router
from api.routers.carry_over import router as carry_over_router
from api.routers.updates import router as updates_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Синхронизация схемы БД на старте: создаём отсутствующие таблицы
    # и достраиваем недостающие столбцы.
    await init_db()
    await _purge_expired_accounts()
    await _cleanup_pending_body_photos()
    from api.services.push_service import push_worker
    from api.services.workout_recalculation import workout_recalculation_worker
    push_stop = asyncio.Event()
    recalculation_stop = asyncio.Event()
    push_task = (
        asyncio.create_task(push_worker(push_stop))
        if os.getenv("PYTEST_CURRENT_TEST") is None
        else None
    )
    recalculation_stop = asyncio.Event()
    recalculation_task = (
        asyncio.create_task(workout_recalculation_worker(recalculation_stop))
        if os.getenv("PYTEST_CURRENT_TEST") is None
        else None
    )
    photo_cleanup_stop = asyncio.Event()
    photo_cleanup_task = (
        asyncio.create_task(scan_photo_cleanup_worker(photo_cleanup_stop))
        if os.getenv("PYTEST_CURRENT_TEST") is None
        else None
    )
    account_purge_stop = asyncio.Event()
    account_purge_task = (
        asyncio.create_task(_account_purge_worker(account_purge_stop))
        if os.getenv("PYTEST_CURRENT_TEST") is None
        else None
    )
    try:
        yield
    finally:
        push_stop.set()
        recalculation_stop.set()
        photo_cleanup_stop.set()
        account_purge_stop.set()
        if push_task is not None:
            await push_task
        if recalculation_task is not None:
            await recalculation_task
        if photo_cleanup_task is not None:
            await photo_cleanup_task
        if account_purge_task is not None:
            await account_purge_task


async def _purge_expired_accounts():
    """Дочистить аккаунты, у которых истёк grace period."""
    try:
        from api.services.account_service import purge_expired
        from app.database import SessionLocal

        async with SessionLocal() as session:
            purged = await purge_expired(session)
        if purged:
            print(f"[account] удалено аккаунтов по истечении срока: {len(purged)}")
    except Exception as exc:  # cleanup must not block API startup
        print(f"[account] чистка удалённых аккаунтов не выполнена: {type(exc).__name__}")


async def _account_purge_worker(stop: asyncio.Event, interval_seconds: float = 3600):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            await _purge_expired_accounts()


async def _cleanup_pending_body_photos():
    try:
        from api.services.body_photos import cleanup_pending_photos
        from app.database import SessionLocal
        async with SessionLocal() as session:
            await cleanup_pending_photos(session)
    except Exception as exc:  # storage may be offline; other API routes must start
        print(f"[body] отложенная чистка фото не выполнена: {type(exc).__name__}")


app = FastAPI(title="Eurith API", lifespan=lifespan)

# Статика изображений техники (free-exercise-db) — отдаём с бэкенда, чтобы в рантайме
# не ходить в GitHub. Файлы кладёт scripts/ingest_exercise_images.py в media/exercises/.
MEDIA_DIR = Path(__file__).resolve().parent.parent / "media"
MEDIA_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/media", StaticFiles(directory=str(MEDIA_DIR)), name="media")

app.include_router(exercises_router, prefix="/exercises", tags=["exercises"])
app.include_router(exercise_aliases_router)
app.include_router(auth_router)
app.include_router(workout_center_router)
app.include_router(workout_history_router)
app.include_router(workout_routines_router)
app.include_router(workout_import_router)
app.include_router(plan_replacement_router)
app.include_router(workouts_router)
app.include_router(splits_router)
app.include_router(mesocycles_router)
app.include_router(microcycles_router)
app.include_router(plans_router)
app.include_router(progress_router)
app.include_router(analytics_router)
app.include_router(exercises_router)
app.include_router(profile_router)
app.include_router(social_router)
app.include_router(social_links_router)
app.include_router(calendar_router)
app.include_router(workout_supersets_router)
app.include_router(data_io_router)
app.include_router(milestones_router)
app.include_router(goals_router)
app.include_router(body_router)
app.include_router(sync_router)
app.include_router(account_router)
app.include_router(nutrition_router)
app.include_router(nutrition_adjustments_router)
app.include_router(nutrition_export_router)
app.include_router(nutrition_guided_router)
app.include_router(nutrition_reset_router)
app.include_router(nutrition_scanner_router)
app.include_router(nutrition_shared_catalog_router)
app.include_router(nutrition_training_review_router)
app.include_router(readiness_router)
app.include_router(periodization_router)
app.include_router(notifications_router)
app.include_router(reports_router)
app.include_router(gym_profiles_router)
app.include_router(releases_router)
app.include_router(internal_releases_router, include_in_schema=False)
app.include_router(webhook_router, include_in_schema=False)
app.include_router(updates_router)
app.include_router(warmups_router)
app.include_router(bands_router)
app.include_router(carry_over_router)

@app.api_route("/health", methods=["GET", "HEAD"])
async def health_check(db: AsyncSession = Depends(get_db)):
    try:
        # Дергаем базу
        await db.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected"}
    except Exception as e:
        # Если база лежит, возвращаем 503 Service Unavailable
        raise HTTPException(status_code=503, detail="Database connection failed")
