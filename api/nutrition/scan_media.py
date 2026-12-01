import asyncio
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, timedelta, timezone
from io import BytesIO
import logging
from uuid import UUID

from PIL import Image
from sqlalchemy import delete, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.admission import fail
from api.nutrition.models import NutritionScanAttempt, NutritionScanMedia
from app.database import SessionLocal


ABANDONED_TTL = timedelta(hours=24)
FRAGMENT_TTL = timedelta(days=30)
PAGE_SIZE = 30
FRAGMENTS = ("nutrition_fragment", "identity_fragment", "extra_identity_fragment")
PHOTO_COLUMNS = ("original", *FRAGMENTS)
logger = logging.getLogger(__name__)


def encode_photo(image: Image.Image) -> bytes:
    target = BytesIO()
    image.convert("RGB").save(target, "JPEG", quality=90)
    return target.getvalue()


def storage_photo(jpeg: bytes) -> bytes:
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
        return encode_photo(image)


def crop_area(box: tuple[int, int, int, int]) -> int:
    x0, y0, x1, y1 = box
    return max(0, x1 - x0) * max(0, y1 - y0)


def photo_fragments(jpeg: bytes, regions) -> dict[str, bytes]:
    result = {}
    kept_box = None
    with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
        width, height = image.size
        for kind, (top, left, bottom, right) in regions:
            if kind not in ("nutrition", "identity"):
                continue
            x0, y0 = left * width // 1000, top * height // 1000
            x1, y1 = (right * width + 999) // 1000, (bottom * height + 999) // 1000
            box = (x0, y0, x1, y1)
            if not 0 <= x0 < x1 <= width or not 0 <= y0 < y1 <= height:
                continue
            area = crop_area(box)
            if kept_box is not None:
                a, b, c, d = kept_box
                overlap = (max(x0, a), max(y0, b), min(x1, c), min(y1, d))
                area += crop_area(kept_box) - crop_area(overlap)
            if area * 20 > width * height * 19:
                continue
            result[f"{kind}_fragment"] = encode_photo(image.crop(box))
            kept_box = box
    return result


def media_filter(owner: int, epoch: UUID, scan_id: UUID):
    return (NutritionScanMedia.app_user_id == owner, NutritionScanMedia.epoch == epoch,
            NutritionScanMedia.scan_id == scan_id)


async def register_photo(db: AsyncSession, owner: int, epoch: UUID, scan_id: UUID,
                         digest: str, image: bytes, now: datetime):
    await db.execute(insert(NutritionScanMedia).values(
        app_user_id=owner, epoch=epoch, scan_id=scan_id, source_sha256=digest,
        original=image, created_at=now, expires_at=now + ABANDONED_TTL,
    ).on_conflict_do_nothing())
    source = await db.scalar(select(NutritionScanMedia.source_sha256).where(*media_filter(owner, epoch, scan_id)))
    if source != digest:
        fail(409, "SCAN_PHOTO_CONFLICT")


async def store_fragments(db: AsyncSession, owner: int, epoch: UUID, scan_id: UUID, now: datetime,
                          fragments: dict[str, bytes]):
    if fragments:
        await db.execute(update(NutritionScanMedia).where(
            *media_filter(owner, epoch, scan_id), NutritionScanMedia.expires_at > now,
            NutritionScanMedia.deleted_at.is_(None), NutritionScanMedia.saved_at.is_(None),
        ).values(**fragments))


async def save_photo_fragments(db: AsyncSession, attempt: NutritionScanAttempt, name: str, now: datetime):
    await db.execute(update(NutritionScanMedia).where(
        *media_filter(attempt.app_user_id, attempt.epoch, attempt.scan_id),
        NutritionScanMedia.expires_at > now, NutritionScanMedia.deleted_at.is_(None),
        NutritionScanMedia.saved_at.is_(None),
    ).values(original=None, saved_at=now, name=name, expires_at=now + FRAGMENT_TTL))


async def delete_photos(db: AsyncSession, owner: int, epoch: UUID, scan_id: UUID, now: datetime):
    await db.execute(update(NutritionScanMedia).where(
        *media_filter(owner, epoch, scan_id), NutritionScanMedia.deleted_at.is_(None),
    ).values(**dict.fromkeys(PHOTO_COLUMNS), deleted_at=now, name=None))


def photo_cursor(created_at: datetime, scan_id: UUID) -> str:
    return urlsafe_b64encode(f"{created_at.isoformat()}|{scan_id}".encode()).decode()


async def list_photos(db: AsyncSession, owner: int, epoch: UUID, now: datetime, before: str | None) -> dict:
    model = NutritionScanMedia
    query = select(model.scan_id, model.created_at, model.expires_at, model.saved_at, model.name).where(
        model.app_user_id == owner, model.epoch == epoch, model.expires_at > now, model.deleted_at.is_(None),
        or_(*(getattr(model, name).is_not(None) for name in PHOTO_COLUMNS)),
    )
    if before is not None:
        try:
            raw_date, raw_id = urlsafe_b64decode(before).decode().split("|")
            date, scan_id = datetime.fromisoformat(raw_date), UUID(raw_id)
            if date.tzinfo is None or photo_cursor(date, scan_id) != before:
                raise ValueError
        except (ValueError, UnicodeError, OverflowError):
            fail(400, "INVALID_PHOTO_CURSOR")
        query = query.where(tuple_(model.created_at, model.scan_id) < (date, scan_id))
    rows = (await db.execute(query.order_by(model.created_at.desc(), model.scan_id.desc()).limit(PAGE_SIZE + 1))).all()
    page = rows[:PAGE_SIZE]
    return {"items": [{"scan_id": row.scan_id, "created_at": row.created_at, "expires_at": row.expires_at,
                       "saved": row.saved_at is not None, "name": row.name} for row in page],
            "next_cursor": photo_cursor(page[-1].created_at, page[-1].scan_id) if len(rows) > PAGE_SIZE else None}


async def purge_expired_photos(db: AsyncSession, now: datetime):
    await db.execute(delete(NutritionScanMedia).where(NutritionScanMedia.expires_at <= now))


async def scan_photo_cleanup_worker(stop: asyncio.Event, interval_seconds: int = 60):
    while not stop.is_set():
        try:
            async with SessionLocal() as db:
                await purge_expired_photos(db, datetime.now(timezone.utc))
                await db.commit()
        except Exception:
            logger.warning("Nutrition photo cleanup failed; it will retry")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass
