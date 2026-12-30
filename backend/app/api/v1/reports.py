from datetime import date, datetime, timezone
from typing import Annotated, Any, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.deps import get_current_user
from app.core.timezone import format_ist_time, today_ist
from app.database import get_db
from app.models.category import Category
from app.models.device import Device
from app.models.enums import HistoryAction, SerialStatus
from app.models.history import SerialHistory
from app.models.inward import InwardBatch, InwardLine
from app.models.outward import OutwardBatch, OutwardLine
from app.models.product import Product
from app.models.serial import SerialNumber
from app.models.shop import Shop
from app.models.user import User
from app.schemas.reports import (
    NeedsAttentionPills,
    OverviewSummaryResponse,
    RecentActivityItem,
    StockByCategoryItem,
    StockByModelItem,
    TodayTimelineItem,
)
from app.services.exporter import (
    export_inward_register_to_pdf,
    export_stock_report_to_excel,
    export_stock_report_to_pdf,
    export_to_csv,
    export_to_excel,
    export_to_pdf,
)

router = APIRouter(prefix="/reports", tags=["reports"])


def create_export_response(
    export_format: str,
    title: str,
    subtitle: str,
    headers: list[str],
    rows: list[list],
    filename_base: str,
) -> Response:
    if export_format == "csv":
        data = export_to_csv(headers, rows)
        return Response(
            content=data,
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename_base}.csv"},
        )
    elif export_format == "xlsx":
        data = export_to_excel(title, headers, rows)
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename_base}.xlsx"},
        )
    elif export_format == "pdf":
        data = export_to_pdf(title, subtitle, headers, rows)
        return Response(
            content=data,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename={filename_base}.pdf"},
        )
    else:
        raise HTTPException(status_code=400, detail="Invalid export format. Must be 'csv', 'xlsx', or 'pdf'.")


@router.get("/overview", response_model=OverviewSummaryResponse)
async def get_overview(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> OverviewSummaryResponse:
    """
    Top metrics for web dashboard:
    - Large headline: items currently on shelves + total received since go-live
    - Today pills: In today, Out today, Recorded only today
    - Bottom 'Needs attention' pills
    """
    today = today_ist()

    # 1. Combined SerialNumber status metrics in a single database aggregation
    res_sn = await db.execute(
        select(
            func.count(SerialNumber.id),
            func.count(case((SerialNumber.status == SerialStatus.available, 1))),
            func.count(case((SerialNumber.status == SerialStatus.damaged, 1))),
            func.count(case((SerialNumber.status == SerialStatus.under_repair, 1))),
        )
    )
    sn_row = res_sn.first()
    received_since_golive = sn_row[0] if sn_row else 0
    tracked_on_shelves = sn_row[1] if sn_row else 0
    damaged_count = sn_row[2] if sn_row else 0
    repair_count = sn_row[3] if sn_row else 0

    # 2. Inward today (only verified inward batches count toward confirmed stock)
    res_in_today = await db.execute(
        select(func.coalesce(func.sum(InwardBatch.quantity), 0)).where(
            InwardBatch.transaction_date == today,
            InwardBatch.verification_status == "verified",
        )
    )
    inward_today = res_in_today.scalar() or 0

    # 3. Combined Outward today (total dispatched quantity and recorded unmatched stock)
    res_out = await db.execute(
        select(
            func.coalesce(func.sum(OutwardBatch.quantity), 0),
            func.coalesce(func.sum(OutwardBatch.unmatched_count), 0),
        ).where(
            OutwardBatch.transaction_date == today,
            OutwardBatch.is_cancelled == False,
        )
    )
    out_row = res_out.first()
    outward_today = out_row[0] if out_row else 0
    recorded_only_today = out_row[1] if out_row else 0

    # 4. Out of stock models (where current_stock_qty == 0 AND has_had_inward == True)
    res_oos = await db.execute(
        select(func.count(Product.id)).where(
            Product.current_stock_qty <= 0,
            Product.has_had_inward == True,
            Product.is_active == True,
        )
    )
    oos_count = res_oos.scalar() or 0

    # 5. Flagged outward reviews
    res_flagged = await db.execute(
        select(func.count(OutwardLine.id)).where(OutwardLine.is_flagged_for_review == True)
    )
    flagged_count = res_flagged.scalar() or 0

    # 6. Pending devices awaiting admin approval
    res_dev = await db.execute(select(func.count(Device.id)).where(Device.is_active == False))
    pending_devices = res_dev.scalar() or 0

    # 7. Pending mobile inward verifications awaiting admin approval
    res_pending_inw = await db.execute(
        select(func.count(InwardBatch.id)).where(InwardBatch.verification_status == "pending")
    )
    pending_inward_verifications = res_pending_inw.scalar() or 0

    all_clear = (
        oos_count == 0
        and flagged_count == 0
        and damaged_count == 0
        and repair_count == 0
        and pending_devices == 0
        and pending_inward_verifications == 0
    )

    pills = NeedsAttentionPills(
        out_of_stock_models=oos_count,
        flagged_outward_reviews=flagged_count,
        damaged_units=damaged_count,
        under_repair_units=repair_count,
        pending_devices=pending_devices,
        pending_inward_verifications=pending_inward_verifications,
        all_clear=all_clear,
    )

    return OverviewSummaryResponse(
        tracked_items_on_shelves=tracked_on_shelves,
        received_since_golive=received_since_golive,
        inward_today=inward_today,
        outward_today=outward_today,
        recorded_only_today=recorded_only_today,
        needs_attention=pills,
    )


def _stock_agg_subqueries():
    """Shared subqueries for per-product serial counts and unmatched non-cancelled outward counts."""
    sn_counts = (
        select(
            SerialNumber.product_id,
            func.count(SerialNumber.id).label("total_received"),
            func.count(case((SerialNumber.status == SerialStatus.available, 1))).label("available_count"),
            func.count(case((SerialNumber.status == SerialStatus.dispatched, 1))).label("dispatched_count"),
            func.count(case((SerialNumber.status == SerialStatus.damaged, 1))).label("damaged_count"),
        )
        .group_by(SerialNumber.product_id)
        .subquery()
    )

    unmatched_counts = (
        select(
            OutwardLine.product_id,
            func.count(OutwardLine.id).label("unmatched_count"),
        )
        .where(
            OutwardLine.is_matched == False,
            OutwardLine.is_cancelled == False,
        )
        .group_by(OutwardLine.product_id)
        .subquery()
    )
    return sn_counts, unmatched_counts


async def _fetch_available_serials_map(
    db: AsyncSession,
    product_ids: list[uuid.UUID],
) -> dict[uuid.UUID, list[str]]:
    """Fetch all available serial numbers for the given product IDs in a single query."""
    if not product_ids:
        return {}
    res = await db.execute(
        select(
            SerialNumber.product_id,
            SerialNumber.serial_number,
            SerialNumber.unit_type,
        )
        .where(
            SerialNumber.product_id.in_(product_ids),
            SerialNumber.status == SerialStatus.available,
        )
        .order_by(SerialNumber.unit_type.asc(), SerialNumber.serial_number.asc())
    )
    sn_map: dict[uuid.UUID, list[str]] = {}
    for pid, sn, ut in res.all():
        ut_norm = (ut or "").strip().lower()
        if ut_norm in ("indoor", "outdoor", "idu", "odu"):
            label = f"{sn} [{ut_norm.upper()}]"
        else:
            label = sn
        sn_map.setdefault(pid, []).append(label)
    return sn_map


async def query_stock_by_model_items(
    db: AsyncSession,
    *,
    category_id: Optional[uuid.UUID] = None,
    category_ids: Optional[list[uuid.UUID]] = None,
    product_id: Optional[uuid.UUID] = None,
    product_ids: Optional[list[uuid.UUID]] = None,
    available_only: bool = False,
    search: Optional[str] = None,
    include_serials: bool = True,
) -> list[StockByModelItem]:
    """Shared query returning StockByModelItem rows with optional available serial numbers."""
    sn_counts, unmatched_counts = _stock_agg_subqueries()
    avail_expr = func.coalesce(sn_counts.c.available_count, 0)

    query = (
        select(
            Product,
            Category.name.label("category_name"),
            avail_expr.label("available_count"),
            func.coalesce(sn_counts.c.dispatched_count, 0).label("dispatched_count"),
            func.coalesce(sn_counts.c.damaged_count, 0).label("damaged_count"),
            func.coalesce(sn_counts.c.total_received, 0).label("total_received"),
            func.coalesce(unmatched_counts.c.unmatched_count, 0).label("unmatched_dispatched_count"),
        )
        .join(Category, Product.category_id == Category.id)
        .outerjoin(sn_counts, Product.id == sn_counts.c.product_id)
        .outerjoin(unmatched_counts, Product.id == unmatched_counts.c.product_id)
        .where(Product.is_active == True)
        .order_by(
            (Product.current_stock_qty > 0).desc(),
            Product.current_stock_qty.desc(),
            Product.name.asc(),
        )
    )

    effective_cids = list(dict.fromkeys([*(category_ids or []), *([category_id] if category_id else [])]))
    effective_pids = list(dict.fromkeys([*(product_ids or []), *([product_id] if product_id else [])]))

    if effective_cids:
        query = query.where(Product.category_id.in_(effective_cids))
    if effective_pids:
        query = query.where(Product.id.in_(effective_pids))
    if available_only:
        query = query.where(or_(Product.current_stock_qty > 0, avail_expr > 0))
    if search and search.strip():
        tokens = [t.strip() for t in search.strip().split() if t.strip()]
        if tokens:
            query = query.where(
                and_(
                    *[
                        or_(
                            Product.name.ilike(f"%{tok}%"),
                            Product.brand.ilike(f"%{tok}%"),
                            Product.model.ilike(f"%{tok}%"),
                            Category.name.ilike(f"%{tok}%"),
                        )
                        for tok in tokens
                    ]
                )
            )

    result = await db.execute(query)
    rows = result.all()

    sn_map: dict[uuid.UUID, list[str]] = {}
    if include_serials and rows:
        pids = [r[0].id for r in rows if (r[2] or 0) > 0]
        sn_map = await _fetch_available_serials_map(db, pids)

    items: list[StockByModelItem] = []
    for p, cat_name, avail, disp, dam, tot_rec, unm_cnt in rows:
        oos_rem = (p.current_stock_qty <= 0 and p.has_had_inward)
        label = "No tracked stock left" if oos_rem else None
        stock_qty = max(0, p.current_stock_qty)

        items.append(
            StockByModelItem(
                product_id=p.id,
                name=p.name,
                brand=p.brand,
                model=p.model,
                category_name=cat_name,
                sku=p.sku,
                available_count=avail,
                dispatched_count=disp,
                damaged_count=dam,
                total_received=tot_rec,
                unmatched_dispatched_count=unm_cnt,
                current_stock_qty=stock_qty,
                out_of_stock_reminder=oos_rem,
                reminder_label=label,
                available_serials=sn_map.get(p.id, []),
            )
        )
    return items


async def query_stock_by_category_items(
    db: AsyncSession,
    *,
    category_id: Optional[uuid.UUID] = None,
    category_ids: Optional[list[uuid.UUID]] = None,
    available_only: bool = True,
) -> list[StockByCategoryItem]:
    """Shared query returning per-category stock summary rows."""
    sn_counts, unmatched_counts = _stock_agg_subqueries()
    avail_expr = func.coalesce(sn_counts.c.available_count, 0)

    stock_sum = func.coalesce(
        func.sum(case((Product.current_stock_qty > 0, Product.current_stock_qty), else_=0)), 0
    )
    avail_sum = func.coalesce(func.sum(avail_expr), 0)

    query = (
        select(
            Category.id.label("category_id"),
            Category.name.label("category_name"),
            func.count(Product.id).label("total_models"),
            func.count(
                case((or_(Product.current_stock_qty > 0, avail_expr > 0), 1))
            ).label("in_stock_models"),
            func.count(
                case((and_(Product.current_stock_qty <= 0, avail_expr <= 0), 1))
            ).label("out_of_stock_models"),
            stock_sum.label("current_stock_qty"),
            avail_sum.label("available_count"),
            func.coalesce(func.sum(func.coalesce(sn_counts.c.dispatched_count, 0)), 0).label("dispatched_count"),
            func.coalesce(func.sum(func.coalesce(sn_counts.c.damaged_count, 0)), 0).label("damaged_count"),
            func.coalesce(func.sum(func.coalesce(sn_counts.c.total_received, 0)), 0).label("total_received"),
            func.coalesce(func.sum(func.coalesce(unmatched_counts.c.unmatched_count, 0)), 0).label("unmatched_dispatched_count"),
        )
        .join(Product, and_(Product.category_id == Category.id, Product.is_active == True))
        .outerjoin(sn_counts, Product.id == sn_counts.c.product_id)
        .outerjoin(unmatched_counts, Product.id == unmatched_counts.c.product_id)
        .group_by(Category.id, Category.name)
        .order_by(stock_sum.desc(), Category.name.asc())
    )

    effective_cids = list(dict.fromkeys([*(category_ids or []), *([category_id] if category_id else [])]))
    if effective_cids:
        query = query.where(Category.id.in_(effective_cids))
    if available_only:
        query = query.having(or_(stock_sum > 0, avail_sum > 0))

    result = await db.execute(query)
    rows = result.all()

    return [
        StockByCategoryItem(
            category_id=r.category_id,
            category_name=r.category_name,
            total_models=r.total_models,
            in_stock_models=r.in_stock_models,
            out_of_stock_models=r.out_of_stock_models,
            current_stock_qty=r.current_stock_qty,
            available_count=r.available_count,
            dispatched_count=r.dispatched_count,
            damaged_count=r.damaged_count,
            total_received=r.total_received,
            unmatched_dispatched_count=r.unmatched_dispatched_count,
        )
        for r in rows
    ]


@router.get("/stock-by-model")
async def get_stock_by_model(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    category_id: Optional[uuid.UUID] = Query(None, description="Filter by category"),
    category_ids: Optional[list[uuid.UUID]] = Query(None, description="Filter by multiple categories"),
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product model"),
    product_ids: Optional[list[uuid.UUID]] = Query(None, description="Filter by multiple product models"),
    available_only: bool = Query(False, description="Only include models with available stock > 0"),
    search: Optional[str] = Query(None, description="Search by product name, brand, model, or category"),
    export: Optional[str] = Query(None, pattern="^(csv|xlsx|pdf)$"),
):
    """
    Stock by model report.
    Supports filtering by category(s), specific model(s), search text, and available-only stock,
    including available serial numbers per model. Supports export via ?export=csv|xlsx|pdf.
    """
    items = await query_stock_by_model_items(
        db,
        category_id=category_id,
        category_ids=category_ids,
        product_id=product_id,
        product_ids=product_ids,
        available_only=available_only,
        search=search,
        include_serials=True,
    )

    selected_pids_count = len(set([*(product_ids or []), *([product_id] if product_id else [])]))
    selected_cids_count = len(set([*(category_ids or []), *([category_id] if category_id else [])]))

    def _model_filter_desc() -> str:
        parts = ["Available Only" if available_only else "All Models"]
        if selected_cids_count > 1:
            parts.append(f"{selected_cids_count} Categories")
        elif selected_cids_count == 1 and items:
            parts.append(f"Category: {items[0].category_name}")
        if selected_pids_count > 1:
            parts.append(f"{len(items)} Selected Models")
        elif selected_pids_count == 1 and items:
            parts.append(f"Model: {items[0].brand} {items[0].model}")
        if search and search.strip():
            parts.append(f"Search: {search.strip()}")
        return " | ".join(parts)

    if export == "pdf":
        report_title = "Available Stock by Model Report" if available_only else "Stock by Model Report"
        pdf_bytes = export_stock_report_to_pdf(
            title=report_title,
            subtitle=f"Godown Inventory Report  •  Exported by {current_user.full_name}",
            mode="model",
            model_rows=[i.model_dump() for i in items],
            filter_desc=_model_filter_desc(),
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=stock_by_model_{date.today()}.pdf"},
        )

    if export == "xlsx":
        report_title = "Available Stock by Model Report" if available_only else "Stock by Model Report"
        xlsx_bytes = export_stock_report_to_excel(
            title=report_title,
            subtitle=f"Godown Inventory Report  •  Exported by {current_user.full_name}",
            mode="model",
            model_rows=[i.model_dump() for i in items],
            filter_desc=_model_filter_desc(),
        )
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=stock_by_model_{date.today()}.xlsx"},
        )

    if export == "csv":
        export_rows = [
            [
                i.name,
                i.category_name,
                i.brand,
                i.model,
                i.current_stock_qty,
                i.available_count,
                i.dispatched_count,
                i.damaged_count,
                i.total_received,
                i.unmatched_dispatched_count,
                i.reminder_label or "In stock",
                ", ".join(i.available_serials) if i.available_serials else "-",
            ]
            for i in items
        ]
        headers = [
            "Product Name", "Category", "Brand", "Model", "Stock Qty",
            "Available", "Dispatched", "Damaged", "Total Inward",
            "Unmatched Outward", "Status", "Available Serial Numbers",
        ]
        report_title = "Available Stock by Model Report" if available_only else "Stock by Model Report"
        return create_export_response(
            export,
            report_title,
            "Global Agencies Godown Management",
            headers,
            export_rows,
            f"stock_by_model_{date.today()}",
        )

    return items


@router.get("/stock-by-category")
async def get_stock_by_category(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    category_id: Optional[uuid.UUID] = Query(None, description="Filter by category"),
    available_only: bool = Query(True, description="Only include categories with available stock > 0"),
    export: Optional[str] = Query(None, pattern="^(csv|xlsx|pdf)$"),
):
    """
    Stock summary grouped by Category.
    Defaults to available_only=True so categories with positive stock are returned immediately.
    """
    items = await query_stock_by_category_items(
        db,
        category_id=category_id,
        available_only=available_only,
    )

    if export == "pdf":
        model_items = await query_stock_by_model_items(
            db,
            category_id=category_id,
            available_only=available_only,
            include_serials=True,
        )
        report_title = "Available Stock by Category Report" if available_only else "Stock by Category Report"
        filter_desc = "Available Only" if available_only else "All Categories"
        if category_id and items:
            filter_desc = f"{items[0].category_name} | {filter_desc}"
        pdf_bytes = export_stock_report_to_pdf(
            title=report_title,
            subtitle=f"Godown Inventory Report  •  Exported by {current_user.full_name}",
            mode="category",
            model_rows=[i.model_dump() for i in model_items],
            category_rows=[c.model_dump() for c in items],
            filter_desc=filter_desc,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=stock_by_category_{date.today()}.pdf"},
        )

    if export == "xlsx":
        model_items = await query_stock_by_model_items(
            db,
            category_id=category_id,
            available_only=available_only,
            include_serials=True,
        )
        report_title = "Available Stock by Category Report" if available_only else "Stock by Category Report"
        filter_desc = "Available Only" if available_only else "All Categories"
        if category_id and items:
            filter_desc = f"{items[0].category_name} | {filter_desc}"
        xlsx_bytes = export_stock_report_to_excel(
            title=report_title,
            subtitle=f"Godown Inventory Report  •  Exported by {current_user.full_name}",
            mode="category",
            model_rows=[i.model_dump() for i in model_items],
            category_rows=[c.model_dump() for c in items],
            filter_desc=filter_desc,
        )
        return Response(
            content=xlsx_bytes,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename=stock_by_category_{date.today()}.xlsx"},
        )

    if export == "csv":
        model_items = await query_stock_by_model_items(
            db,
            category_id=category_id,
            available_only=available_only,
            include_serials=True,
        )
        cat_serials: dict[str, list[str]] = {}
        for m in model_items:
            if m.available_serials:
                cat_serials.setdefault(m.category_name, []).extend(
                    f"{m.brand} {m.model}: {sn}" for sn in m.available_serials
                )
        export_rows = [
            [
                r.category_name,
                r.total_models,
                r.in_stock_models,
                r.out_of_stock_models,
                r.current_stock_qty,
                r.available_count,
                r.dispatched_count,
                r.damaged_count,
                r.total_received,
                r.unmatched_dispatched_count,
                ", ".join(cat_serials.get(r.category_name, [])) or "-",
            ]
            for r in items
        ]
        headers = [
            "Category", "Total Models", "In-Stock Models", "Out-of-Stock Models",
            "Available Stock Qty", "Available Serials", "Dispatched", "Damaged",
            "Total Inward", "Unmatched Outward", "Available Serial Numbers",
        ]
        report_title = "Available Stock by Category Report" if available_only else "Stock by Category Report"
        return create_export_response(
            export,
            report_title,
            "Global Agencies Godown Management",
            headers,
            export_rows,
            f"stock_by_category_{date.today()}",
        )

    return items


@router.get("/today-timeline", response_model=list[TodayTimelineItem])
async def get_today_timeline(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(50, ge=1, le=100),
) -> list[TodayTimelineItem]:
    """
    Main area Right column: "Today" vertical movements timeline.
    Shows dispatches with shop names, inward scans, and returns.
    """
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    query = (
        select(
            SerialHistory,
            Shop.name.label("shop_name"),
            User.full_name.label("user_name"),
            Product.name.label("product_name"),
        )
        .outerjoin(Shop, SerialHistory.shop_id == Shop.id)
        .join(User, SerialHistory.user_id == User.id)
        .outerjoin(SerialNumber, SerialHistory.serial_number_id == SerialNumber.id)
        .outerjoin(Product, SerialNumber.product_id == Product.id)
        .where(SerialHistory.created_at >= today_start)
        .order_by(SerialHistory.created_at.desc())
        .limit(limit)
    )
    result = await db.execute(query)
    rows = result.all()

    items = []
    for h, s_name, u_name, p_name in rows:
        p_display = p_name or "Appliance"
        dot = "indigo"
        desc = ""

        if h.action == HistoryAction.inward_recorded:
            dot = "green"
            desc = f"{h.serial_text} ({p_display}) scanned in"
        elif h.action in (HistoryAction.dispatched_matched, HistoryAction.dispatched_unmatched, HistoryAction.dispatched_flagged):
            dot = "amber"
            dest = f" to {s_name}" if s_name else ""
            tag = " [unmatched]" if h.action == HistoryAction.dispatched_unmatched else ""
            desc = f"{h.serial_text} out{dest}{tag}"
        elif h.action == HistoryAction.returned:
            dot = "indigo"
            src = f" from {s_name}" if s_name else ""
            desc = f"{h.serial_text} returned{src}"
        elif h.action == HistoryAction.inspected:
            dot = "green" if h.to_status == SerialStatus.available else "red"
            desc = f"{h.serial_text} inspected ({h.to_status.value if h.to_status else ''})"
        else:
            dot = "red"
            desc = f"{h.serial_text} marked {h.to_status.value if h.to_status else ''}"

        items.append(
            TodayTimelineItem(
                id=h.id,
                timestamp=h.created_at,
                action=h.action.value,
                serial_number=h.serial_text,
                product_name=p_display,
                shop_name=s_name,
                user_name=u_name,
                dot_color=dot,
                description=desc,
            )
        )
    return items


@router.get("/recent-activity", response_model=list[RecentActivityItem])
async def get_recent_activity(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(10, ge=1, le=50),
) -> list[RecentActivityItem]:
    """
    Lightweight latest stock movements across inward, outward, returns, and inspections.
    Uses the indexed SerialHistory.created_at column with LIMIT for sub-millisecond reads.
    """
    serial_product = aliased(Product)
    outward_product = aliased(Product)

    query = (
        select(
            SerialHistory,
            Shop.name.label("shop_name"),
            User.full_name.label("user_name"),
            func.coalesce(serial_product.name, outward_product.name).label("product_name"),
            func.coalesce(serial_product.model, outward_product.model).label("product_model"),
        )
        .outerjoin(Shop, SerialHistory.shop_id == Shop.id)
        .join(User, SerialHistory.user_id == User.id)
        .outerjoin(SerialNumber, SerialHistory.serial_number_id == SerialNumber.id)
        .outerjoin(serial_product, SerialNumber.product_id == serial_product.id)
        .outerjoin(OutwardBatch, SerialHistory.outward_batch_id == OutwardBatch.id)
        .outerjoin(outward_product, OutwardBatch.product_id == outward_product.id)
        .order_by(SerialHistory.created_at.desc())
        .limit(limit)
    )
    rows = (await db.execute(query)).all()

    items: list[RecentActivityItem] = []
    for h, s_name, u_name, p_name, p_model in rows:
        if h.action == HistoryAction.inward_recorded:
            dot = "green"
            title = "Stock Received"
        elif h.action in (
            HistoryAction.dispatched_matched,
            HistoryAction.dispatched_unmatched,
            HistoryAction.dispatched_flagged,
        ):
            dot = "amber"
            title = "Stock Dispatched"
        elif h.action == HistoryAction.returned:
            dot = "indigo"
            title = "Stock Returned"
        elif h.action == HistoryAction.inspected:
            dot = "green" if h.to_status == SerialStatus.available else "red"
            title = "Serial Inspected"
        else:
            dot = "red"
            status_txt = h.to_status.value.replace("_", " ").title() if h.to_status else "Updated"
            title = f"Marked {status_txt}"

        items.append(
            RecentActivityItem(
                id=h.id,
                timestamp=h.created_at,
                action=h.action.value,
                title=title,
                serial_number=h.serial_text,
                product_name=p_name or "Appliance",
                model=p_model,
                shop_name=s_name,
                user_name=u_name,
                dot_color=dot,
            )
        )
    return items


@router.get("/stock-out")
async def get_stock_out_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    shop_id: Optional[uuid.UUID] = Query(None, description="Filter by shop"),
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product"),
    date_from: Optional[date] = Query(None, description="Filter from date"),
    date_to: Optional[date] = Query(None, description="Filter to date"),
    is_matched: Optional[bool] = Query(None, description="Filter matched vs recorded only"),
    export: Optional[str] = Query(None, pattern="^(csv|xlsx|pdf)$"),
):
    """
    Stock out report: shows every outward line with 'Matched' vs 'Recorded only' column.
    Filterable by shop, product, and date.
    """
    query = (
        select(
            OutwardLine,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop.name.label("shop_name"),
            Shop.city.label("shop_city"),
            OutwardBatch.delivery_reference,
            User.full_name.label("dispatcher_name"),
        )
        .join(Product, OutwardLine.product_id == Product.id)
        .join(Shop, OutwardLine.shop_id == Shop.id)
        .join(OutwardBatch, OutwardLine.batch_id == OutwardBatch.id)
        .join(User, OutwardBatch.dispatched_by_user_id == User.id)
        .order_by(OutwardLine.transaction_date.desc(), OutwardLine.created_at.desc())
    )

    if shop_id:
        query = query.where(OutwardLine.shop_id == shop_id)
    if product_id:
        query = query.where(OutwardLine.product_id == product_id)
    if date_from:
        query = query.where(OutwardLine.transaction_date >= date_from)
    if date_to:
        query = query.where(OutwardLine.transaction_date <= date_to)
    if is_matched is not None:
        query = query.where(OutwardLine.is_matched == is_matched)

    # Exclude cancelled outward dispatches
    query = query.where(OutwardLine.is_cancelled == False)

    result = await db.execute(query)
    rows = result.all()

    items = []
    export_rows = []
    for l, p_name, p_brand, p_model, s_name, s_city, del_ref, u_name in rows:
        label = "Flagged" if l.is_flagged_for_review else ("Matched" if l.is_matched else "Recorded only")
        entry = {
            "id": l.id,
            "transaction_date": l.transaction_date,
            "serial_number": l.serial_text,
            "unit_type": l.unit_type,
            "product_name": p_name,
            "brand": p_brand,
            "model": p_model,
            "shop_name": s_name,
            "shop_city": s_city,
            "delivery_reference": del_ref,
            "is_matched": l.is_matched,
            "status_label": label,
            "dispatcher_name": u_name,
        }
        items.append(entry)

        if export:
            s_text = f"{l.serial_text} ({l.unit_type.capitalize()})" if l.unit_type else l.serial_text
            export_rows.append(
                [
                    str(l.transaction_date),
                    s_text,
                    p_name,
                    f"{s_name} ({s_city})",
                    del_ref or "-",
                    label,
                    u_name,
                ]
            )

    if export:
        headers = ["Date", "Serial Number", "Product Model", "Destination Shop", "Delivery Ref", "Match Status", "Dispatched By"]
        return create_export_response(
            export,
            "Stock Out Dispatch Report",
            f"Filter: {len(items)} records",
            headers,
            export_rows,
            f"stock_out_{date.today()}",
        )

    return items


@router.get("/unmatched-outward")
async def get_unmatched_outward_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    shop_id: Optional[uuid.UUID] = Query(None, description="Filter by shop"),
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product"),
    date_from: Optional[date] = Query(None, description="Filter from date"),
    date_to: Optional[date] = Query(None, description="Filter to date"),
    export: Optional[str] = Query(None, pattern="^(csv|xlsx|pdf)$"),
):
    """
    Dedicated "Unmatched Outward" report:
    Lists every serial dispatched without an inward record (pre-go-live stock).
    Filterable by shop, model, and date.
    """
    return await get_stock_out_report(
        current_user=current_user,
        db=db,
        shop_id=shop_id,
        product_id=product_id,
        date_from=date_from,
        date_to=date_to,
        is_matched=False,
        export=export,
    )


@router.get("/damaged")
async def get_damaged_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product"),
    export: Optional[str] = Query(None, pattern="^(csv|xlsx|pdf)$"),
):
    """
    Damaged and Under-Repair stock report.
    """
    query = (
        select(
            SerialNumber,
            Product.name.label("product_name"),
            Product.brand.label("product_brand"),
            Product.model.label("product_model"),
            Shop.name.label("shop_name"),
        )
        .join(Product, SerialNumber.product_id == Product.id)
        .outerjoin(Shop, SerialNumber.last_shop_id == Shop.id)
        .where(SerialNumber.status.in_([SerialStatus.damaged, SerialStatus.under_repair]))
        .order_by(SerialNumber.updated_at.desc())
    )

    if product_id:
        query = query.where(SerialNumber.product_id == product_id)

    result = await db.execute(query)
    rows = result.all()

    items = []
    export_rows = []
    for sn, p_name, p_brand, p_model, s_name in rows:
        entry = {
            "id": sn.id,
            "serial_number": sn.serial_number,
            "unit_type": sn.unit_type,
            "product_name": p_name,
            "brand": p_brand,
            "model": p_model,
            "status": sn.status.value,
            "last_shop_name": s_name,
            "updated_at": sn.updated_at,
        }
        items.append(entry)

        if export:
            sn_text = f"{sn.serial_number} ({sn.unit_type.capitalize()})" if sn.unit_type else sn.serial_number
            export_rows.append(
                [
                    sn_text,
                    p_name,
                    p_brand,
                    p_model,
                    sn.status.value.replace("_", " ").title(),
                    s_name or "Godown",
                    str(sn.updated_at.date() if sn.updated_at else "-"),
                ]
            )

    if export:
        headers = ["Serial Number", "Product", "Brand", "Model", "Condition", "Location/Shop", "Date Marked"]
        return create_export_response(
            export,
            "Damaged & Under Repair Report",
            f"Attention list: {len(items)} items",
            headers,
            export_rows,
            f"damaged_stock_{date.today()}",
        )

    return items


@router.get("/today-inward-serials")
async def get_today_inward_serials_report(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    product_id: Optional[uuid.UUID] = Query(None, description="Filter by product"),
    inward_type: Optional[str] = Query(None, description="Filter by inward type (stock_in, return, damaged)"),
    date_from: Optional[date] = Query(None, description="Filter from date"),
    date_to: Optional[date] = Query(None, description="Filter to date"),
    export: Optional[str] = Query(None, pattern="^(csv|xlsx|pdf)$"),
):
    """
    Today Inward Serial Register (Grouped by Model):
    Lists every serial number inwarded today, grouped by product model with inward type and timestamps.
    """
    today = today_ist()
    target_date_from = date_from or today
    target_date_to = date_to or today

    if target_date_from == target_date_to:
        date_label = target_date_from.strftime("%d %b %Y").upper()
        report_title = f"INWARD SERIAL REGISTER - {date_label}"
    else:
        d_from_str = target_date_from.strftime("%d %b %Y").upper()
        d_to_str = target_date_to.strftime("%d %b %Y").upper()
        report_title = f"INWARD SERIAL REGISTER - {d_from_str} TO {d_to_str}"

    query = (
        select(
            InwardBatch,
            InwardLine,
            SerialNumber,
            Product,
            Category.name.label("category_name"),
            User.full_name.label("receiver_name"),
        )
        .join(InwardLine, InwardBatch.id == InwardLine.batch_id)
        .join(SerialNumber, InwardLine.serial_number_id == SerialNumber.id)
        .join(Product, InwardBatch.product_id == Product.id)
        .join(Category, Product.category_id == Category.id)
        .join(User, InwardBatch.received_by_user_id == User.id)
        .where(
            InwardBatch.verification_status == "verified",
            or_(
                InwardBatch.transaction_date.between(target_date_from, target_date_to),
                func.date(func.timezone("Asia/Kolkata", InwardBatch.created_at)).between(target_date_from, target_date_to),
            )
        )
        .order_by(
            Product.brand.asc(),
            Product.model.asc(),
            InwardBatch.created_at.asc(),
            SerialNumber.serial_number.asc(),
        )
    )

    if product_id:
        query = query.where(InwardBatch.product_id == product_id)
    if inward_type:
        query = query.where(InwardBatch.inward_type == inward_type)

    result = await db.execute(query)
    db_rows = result.all()

    groups_map: dict[uuid.UUID, dict[str, Any]] = {}
    export_rows = []
    stock_in_cnt = 0
    returns_cnt = 0
    damaged_cnt = 0

    for idx, (b, line, sn, prod, cat_name, u_name) in enumerate(db_rows, start=1):
        if prod.id not in groups_map:
            groups_map[prod.id] = {
                "product_id": prod.id,
                "brand": prod.brand or "Unknown",
                "model": prod.model or prod.name,
                "product_name": prod.name,
                "category": cat_name,
                "serials": [],
            }

        inw_type = b.inward_type or "stock_in"
        if inw_type == "return":
            returns_cnt += 1
            inw_label = "Return"
        elif inw_type == "damaged":
            damaged_cnt += 1
            inw_label = "Damaged"
        else:
            stock_in_cnt += 1
            inw_label = "Stock In"

        time_str = format_ist_time(b.created_at)

        item_data = {
            "serial_number": sn.serial_number,
            "unit_type": sn.unit_type or "-",
            "inward_type": inw_label,
            "reference": b.invoice_reference or "-",
            "time": time_str,
            "received_by": u_name,
        }
        groups_map[prod.id]["serials"].append(item_data)

        if export:
            export_rows.append([
                idx,
                prod.brand,
                prod.model,
                sn.serial_number,
                sn.unit_type or "-",
                inw_label,
                b.invoice_reference or "-",
                time_str,
                u_name,
            ])

    model_groups = list(groups_map.values())
    total_serials = len(db_rows)

    if export == "pdf":
        totals = {
            "total_models": len(model_groups),
            "total_serials": total_serials,
            "stock_in": stock_in_cnt,
            "returns": returns_cnt,
            "damaged": damaged_cnt,
        }
        filter_desc = "All Models"
        if product_id and model_groups:
            first_grp = model_groups[0]
            filter_desc = f"{first_grp['brand']} {first_grp['model']}"
        elif product_id:
            p_res = await db.execute(select(Product).where(Product.id == product_id))
            p_obj = p_res.scalar_one_or_none()
            if p_obj:
                filter_desc = f"{p_obj.brand} {p_obj.model}"

        pdf_bytes = export_inward_register_to_pdf(
            title=report_title,
            subtitle=f"Global Agencies Godown Management  •  Exported by {current_user.full_name}",
            filter_desc=filter_desc,
            model_groups=model_groups,
            totals=totals,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=today_inward_register_{target_date_from}.pdf"},
        )
    elif export in ("csv", "xlsx"):
        headers = ["#", "Brand", "Model", "Serial Number", "Unit", "Inward Type", "Reference", "Time", "Received By"]
        return create_export_response(
            export,
            report_title,
            f"Global Agencies Godown Management  •  {total_serials} serials inwarded",
            headers,
            export_rows,
            f"today_inward_register_{target_date_from}",
        )

    return {
        "report_title": report_title,
        "date_from": str(target_date_from),
        "date_to": str(target_date_to),
        "total_models": len(model_groups),
        "total_serials": total_serials,
        "stock_in_count": stock_in_cnt,
        "returns_count": returns_cnt,
        "damaged_count": damaged_cnt,
        "groups": model_groups,
    }