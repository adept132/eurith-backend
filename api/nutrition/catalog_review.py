from datetime import datetime, timezone
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.nutrition.admission import fail
from api.nutrition.models import NutritionScanMedia, NutritionState
from api.nutrition.schemas import WireModel
from api.nutrition.shared_catalog import REQUIRED_CONFIRMATIONS, lock_shared_catalog
from api.nutrition.shared_catalog_models import (
    SharedCatalogConfirmation, SharedCatalogProduct, SharedCatalogReport, SharedCatalogVariant,
)
from api.services.models import AppUser


QueueStatus = Literal["pending", "reviewed", "all"]
FragmentKind = Literal["nutrition", "identity", "extra_identity"]
ReportReason = Literal["nutrition", "basis", "identity", "other"]
FRAGMENTS = {
    "nutrition": NutritionScanMedia.nutrition_fragment,
    "identity": NutritionScanMedia.identity_fragment,
    "extra_identity": NutritionScanMedia.extra_identity_fragment,
}
KEPT_BELOW_THRESHOLD = "keep_published_below_threshold"


class ReviewDecision(WireModel):
    action: Literal["keep_published", "make_current"]
    expected_published_variant_id: UUID | None


class ReportRequest(WireModel):
    reason: ReportReason


async def report_variant(db: AsyncSession, owner: int, variant_id: UUID, reason: ReportReason):
    await lock_shared_catalog(db)
    if await db.get(SharedCatalogReport, (owner, variant_id)) is not None:
        return
    variant = await db.get(SharedCatalogVariant, variant_id)
    if variant is None:
        fail(404, "catalog_variant_not_found")
    if variant.published_at is None:
        fail(409, "catalog_version_changed")
    await db.execute(insert(SharedCatalogReport).values(
        app_user_id=owner, variant_id=variant_id, reason=reason,
    ).on_conflict_do_nothing())


async def close_variant_reports(db: AsyncSession, variant_id: UUID):
    await db.execute(update(SharedCatalogReport).where(
        SharedCatalogReport.variant_id == variant_id, SharedCatalogReport.resolved_at.is_(None),
    ).values(resolved_at=func.now()))


async def dismiss_reports(db: AsyncSession, variant_id: UUID):
    await lock_shared_catalog(db)
    variant = await db.get(SharedCatalogVariant, variant_id)
    if variant is None:
        fail(404, "catalog_variant_not_found")
    if variant.published_at is None:
        fail(409, "review_publication_changed")
    await close_variant_reports(db, variant_id)


async def open_report_counts(db: AsyncSession, ids: list[UUID]) -> dict[UUID, list[dict]]:
    report = SharedCatalogReport
    rows = await db.execute(select(report.variant_id, report.reason, func.count()).where(
        report.variant_id.in_(ids), report.resolved_at.is_(None),
    ).group_by(report.variant_id, report.reason).order_by(report.reason))
    counts = {}
    for variant_id, reason, total in rows:
        counts.setdefault(variant_id, []).append({"reason": reason, "count": total})
    return counts


def counted_variants():
    counts = select(SharedCatalogConfirmation.variant_id, func.count().label("votes")).group_by(
        SharedCatalogConfirmation.variant_id,
    ).subquery()
    votes = func.coalesce(counts.c.votes, 0).label("votes")
    variants = select(SharedCatalogVariant, votes).outerjoin(counts, counts.c.variant_id == SharedCatalogVariant.id)
    return variants, votes


def dispute_is_pending(variant: SharedCatalogVariant, count: int) -> bool:
    return variant.published_at is None and (
        variant.review_status is None
        or (variant.review_status == KEPT_BELOW_THRESHOLD and count >= REQUIRED_CONFIRMATIONS)
    )


def product_payload(variants, barcode: str | None, reports: dict[UUID, list[dict]]) -> dict:
    first, _ = variants[0]
    published = next((variant for variant, _ in variants if variant.published_at is not None), None)
    items = []
    for variant, count in sorted(variants, key=lambda pair: (pair[0].published_at is None, pair[0].id)):
        food = variant.food
        energy = variant.printed_energy_joules
        state = "current" if variant.published_at is not None else (
            "pending" if dispute_is_pending(variant, count) else "reviewed"
        )
        items.append({
            "id": str(variant.id), "name": food["name"], "brand": food.get("brand"),
            "basis": {"kind": variant.basis_kind, **food["basis"]},
            "printed_energy_joules": format(energy.normalize(), "f") if energy is not None else None,
            "nutrients": food["nutrients"], "confirmation_count": count,
            "review_state": state, "decision": variant.review_status,
            "reviewed_at": variant.reviewed_at, "published_at": variant.published_at,
            "reports": reports.get(variant.id, []),
        })
    return {"product_id": str(first.product_id), "barcode": barcode,
            "published_variant_id": str(published.id) if published is not None else None, "variants": items}


async def review_queue(db: AsyncSession, status: QueueStatus, limit: int, after: UUID | None) -> dict:
    variants, votes = counted_variants()
    # Page on products, so all variants of a disputed product appear together.
    disputed = variants.with_only_columns(SharedCatalogVariant.product_id).group_by(
        SharedCatalogVariant.product_id,
    )
    multiple = func.count() > 1
    report = SharedCatalogReport
    report_ids = select(report.variant_id)
    variant_id = SharedCatalogVariant.id
    pending = and_(SharedCatalogVariant.published_at.is_(None), or_(
        SharedCatalogVariant.review_status.is_(None),
        and_(SharedCatalogVariant.review_status == KEPT_BELOW_THRESHOLD, votes >= REQUIRED_CONFIRMATIONS),
    ))
    if status == "pending":
        disputed = disputed.having(or_(and_(multiple, func.bool_or(pending)),
            func.bool_or(variant_id.in_(report_ids.where(report.resolved_at.is_(None))))))
    elif status == "reviewed":
        disputed = disputed.having(or_(
            and_(multiple, func.bool_or(and_(SharedCatalogVariant.reviewed_at.is_not(None), ~pending))),
            func.bool_or(variant_id.in_(report_ids.where(report.resolved_at.is_not(None)))),
        ))
    else:
        disputed = disputed.having(or_(multiple, func.bool_or(variant_id.in_(report_ids))))
    if after is not None:
        disputed = disputed.where(SharedCatalogVariant.product_id > after)
    page = disputed.order_by(SharedCatalogVariant.product_id).limit(limit + 1).cte()
    rows = await db.execute(variants.join(page, page.c.product_id == SharedCatalogVariant.product_id).join(
        SharedCatalogProduct, SharedCatalogProduct.id == SharedCatalogVariant.product_id,
    ).add_columns(SharedCatalogProduct.barcode).order_by(SharedCatalogVariant.product_id, SharedCatalogVariant.id))
    products = {}
    for variant, count, barcode in rows:
        pairs, _ = products.setdefault(variant.product_id, ([], barcode))
        pairs.append((variant, count))
    visible = list(products.values())[:limit]
    reports = await open_report_counts(db, [variant.id for pairs, _ in visible for variant, _ in pairs])
    entries = [product_payload(pairs, barcode, reports) for pairs, barcode in visible]
    return {"items": entries, "next_after": entries[-1]["product_id"] if len(products) > limit else None}


async def resolve_variant(db: AsyncSession, variant_id: UUID, reviewer: str, decision: ReviewDecision) -> dict:
    # The same lock is held when scans establish product identity, count votes and publish.
    await lock_shared_catalog(db)
    variant = await db.get(SharedCatalogVariant, variant_id)
    if variant is None:
        fail(404, "review_variant_not_found")
    product = await db.get(SharedCatalogProduct, variant.product_id)
    variants, _ = counted_variants()
    pairs = (await db.execute(variants.where(SharedCatalogVariant.product_id == variant.product_id))).all()
    if len(pairs) < 2:
        fail(409, "review_variant_not_disputed")
    current = next((item for item, _ in pairs if item.published_at is not None), None)
    if (current.id if current is not None else None) != decision.expected_published_variant_id:
        fail(409, "review_publication_changed")
    votes = next(count for item, count in pairs if item.id == variant_id)
    if not dispute_is_pending(variant, votes):
        fail(409, "review_already_resolved")
    now = datetime.now(timezone.utc)
    if decision.action == "keep_published":
        if current is None:
            fail(409, "review_no_published_variant")
        variant.review_status = "keep_published" if votes >= REQUIRED_CONFIRMATIONS else KEPT_BELOW_THRESHOLD
    else:
        # Hold the qualifying confirmations through commit even if a contributor account is being purged.
        confirmations = await db.scalars(select(SharedCatalogConfirmation.app_user_id).where(
            SharedCatalogConfirmation.variant_id == variant.id,
        ).order_by(SharedCatalogConfirmation.app_user_id).limit(REQUIRED_CONFIRMATIONS).with_for_update(
            read=True, key_share=True,
        ))
        if len(confirmations.all()) < REQUIRED_CONFIRMATIONS:
            fail(409, "review_not_enough_confirmations")
        if current is not None:
            current.published_at = None
            current.review_status, current.reviewed_at, current.reviewed_by = "superseded", now, reviewer
            await close_variant_reports(db, current.id)
            await db.flush()
            barcode = current.food.get("barcode")
            if barcode is not None and barcode == product.barcode and variant.food.get("barcode") is None:
                variant.food = {**variant.food, "barcode": barcode}
        variant.published_at = now
        variant.review_status = "made_current"
    variant.reviewed_at, variant.reviewed_by = now, reviewer
    reports = await open_report_counts(db, [item.id for item, _ in pairs])
    return {"product": product_payload(pairs, product.barcode, reports)}


def active_fragment_rows(statement, variant_id: UUID):
    media = NutritionScanMedia
    confirmation = SharedCatalogConfirmation
    return statement.select_from(media).join(confirmation, and_(
        confirmation.app_user_id == media.app_user_id, confirmation.epoch == media.epoch,
        confirmation.scan_id == media.scan_id, confirmation.jpeg_sha256 == media.source_sha256,
    )).join(NutritionState, and_(NutritionState.app_user_id == media.app_user_id, NutritionState.epoch == media.epoch)
    ).join(AppUser, AppUser.id == media.app_user_id).where(
        confirmation.variant_id == variant_id, AppUser.is_active.is_(True),
        AppUser.deletion_requested_at.is_(None), media.saved_at.is_not(None), media.deleted_at.is_(None),
        media.expires_at > func.now(),
    )


def evidence_id(owner: int, epoch: UUID, scan: UUID) -> UUID:
    return uuid5(NAMESPACE_URL, f"eurith-nutrition-catalog-review:{owner}:{epoch}:{scan}")


async def list_fragments(db: AsyncSession, variant_id: UUID, limit: int, offset: int) -> dict:
    media = NutritionScanMedia
    flags = {kind: column.is_not(None) for kind, column in FRAGMENTS.items()}
    rows = await db.execute(active_fragment_rows(select(
        media.app_user_id, media.epoch, media.scan_id, media.expires_at,
        *(flag.label(kind) for kind, flag in flags.items()),
    ), variant_id).where(or_(*flags.values())).order_by(
        media.saved_at.desc(), media.scan_id, media.app_user_id,
    ).offset(offset).limit(limit + 1))
    entries = [{"scan_id": str(row.scan_id), "evidence_id": str(evidence_id(row.app_user_id, row.epoch, row.scan_id)),
                "expires_at": row.expires_at, "kinds": [kind for kind in flags if row._mapping[kind]]} for row in rows]
    return {"items": entries[:limit], "next_offset": offset + limit if len(entries) > limit else None}


async def read_fragment(db: AsyncSession, variant_id: UUID, scan_id: UUID, proof: UUID, kind: FragmentKind) -> bytes:
    media = NutritionScanMedia
    column = FRAGMENTS[kind]
    # A scan UUID is client-assigned and may match for two contributors. Select by the opaque evidence ID too.
    candidates = await db.execute(active_fragment_rows(select(media.app_user_id, media.epoch), variant_id).where(
        media.scan_id == scan_id, column.is_not(None),
    ))
    selected = next(((owner, epoch) for owner, epoch in candidates if evidence_id(owner, epoch, scan_id) == proof), None)
    if selected is None:
        fail(404, "review_fragment_not_found")
    owner, epoch = selected
    content = await db.scalar(active_fragment_rows(select(column), variant_id).where(
        media.app_user_id == owner, media.epoch == epoch, media.scan_id == scan_id,
    ))
    if content is None:
        fail(404, "review_fragment_not_found")
    return content
